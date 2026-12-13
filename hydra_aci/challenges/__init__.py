"""Typed, provider-neutral challenge handling for Head 7.

This package contains no browser mutation code and no long-lived plaintext
credentials. Head 7 classifies and coordinates challenges, Head 6 owns
credentials, and Head 5 applies a one-shot solution to the browser.
"""

from .detector import ChallengeDetector
from .engine import ChallengeSolver
from .models import ChallengeDescriptor, ChallengeKind, SolutionLease
from .payloads import ProviderTaskCompiler, UnsupportedChallenge

__all__ = [
    "ChallengeDescriptor",
    "ChallengeDetector",
    "ChallengeKind",
    "ChallengeSolver",
    "ProviderTaskCompiler",
    "SolutionLease",
    "UnsupportedChallenge",
]
