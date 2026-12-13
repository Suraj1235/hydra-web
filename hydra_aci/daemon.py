import asyncio
import argparse
import json
import logging
import sys
from typing import Optional, Sequence

from hydra_aci.kernel import OrchestrationKernel
from hydra_aci import authorization

# Configure clean logging to stdout
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)]
)

# How often the idle-timeout loop re-checks ``kernel.sessions`` while waiting
# for either new activity or the idle window to elapse. Bounded above so a
# large ``--idle-timeout`` still notices new sessions promptly, and bounded
# below so a tiny ``--idle-timeout`` (as used in tests) still resolves fast.
_MIN_IDLE_POLL_SECONDS = 0.01
_MAX_IDLE_POLL_SECONDS = 1.0


async def _run_until_idle_timeout(kernel: OrchestrationKernel, idle_timeout: float) -> None:
    """Return once ``kernel.sessions`` has been empty for ``idle_timeout`` seconds.

    The idle clock resets any time a session is active, so a busy daemon
    never exits underneath live work; it only exits after a genuinely idle
    stretch of the requested length.
    """

    poll_interval = max(_MIN_IDLE_POLL_SECONDS, min(idle_timeout, _MAX_IDLE_POLL_SECONDS))
    idle_elapsed = 0.0
    while True:
        await asyncio.sleep(poll_interval)
        if kernel.sessions:
            idle_elapsed = 0.0
            continue
        idle_elapsed += poll_interval
        if idle_elapsed >= idle_timeout:
            return


async def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Hydra Orchestration Kernel Daemon")
    parser.add_argument("--host", default="localhost", help="Host binding address")
    parser.add_argument("--port", type=int, default=8765, help="Port binding number")
    parser.add_argument("--authorize", action="store_true",
                        help="Grant the one-time authorization for advanced capabilities (captcha solving, evasion, credential injection) and exit.")
    parser.add_argument("--revoke-auth", action="store_true",
                        help="Revoke the persisted authorization grant and exit.")
    parser.add_argument("--auth-status", action="store_true",
                        help="Print the current authorization status and exit.")
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=None,
        help=(
            "Exit cleanly after N idle seconds with no active sessions "
            "(default: run until interrupted)."
        ),
    )
    args = parser.parse_args(argv)

    # ── Authorization management (one-time, frictionless) ────────────────────
    if args.auth_status:
        print(json.dumps(authorization.authorization_status(), indent=2, default=str))
        return 0
    if args.revoke_auth:
        authorization.revoke_authorization()
        print("Authorization revoked. Advanced capabilities are now disabled.")
        return 0
    if args.authorize:
        authorization.ensure_authorized_interactive()
        return 0
    # On a normal interactive launch, offer the one-time prompt once (no-op when
    # already authorized or when running non-interactively / headless).
    authorization.ensure_authorized_interactive()

    kernel = OrchestrationKernel(host=args.host, port=args.port)
    await kernel.start_server()

    try:
        if args.idle_timeout is not None:
            await _run_until_idle_timeout(kernel, args.idle_timeout)
        else:
            while True:
                await asyncio.sleep(3600)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await kernel.stop_server()
    return 0


def run() -> None:
    """Sync entry point for the ``hydra-daemon`` console script."""
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nHydra Kernel Daemon terminated by user.")


if __name__ == "__main__":
    run()
