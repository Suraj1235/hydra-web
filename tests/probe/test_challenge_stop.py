"""Pure-decision tests for ``hydra_aci.probe._challenge_detected``.

``_challenge_detected`` is the guard that forces ``_stop_reason`` to
``"challenge_detected"`` ahead of every other stop condition -- the probe
loop must never keep clicking through a CAPTCHA/MFA/3-D-Secure challenge.
Today it reads two shapes off the mounted session:

    * ``session["challenge_detected"]`` -- a plain boolean flag.
    * ``session["challenge_events"]`` -- a list of dicts, each with a
      ``status`` or ``outcome`` key; a challenge is "detected" when any event
      reports ``blocked``, ``detected``, or ``pending`` (case-insensitive).

These tests also document the known Wave-0 gap noted in the grounding brief:
H7's ``resolve_challenge``/``detect_challenge`` do not yet populate
``session["challenge_events"]`` -- that wiring is Wave-2 scope. Until then,
``_challenge_detected`` only reacts to whatever shape a caller places on the
session dict, which is what these tests pin down.
"""

from __future__ import annotations

from hydra_aci.probe import ProbeBudget, _challenge_detected, probe_site


class TestChallengeDetectedFlag:
    def test_true_when_flag_set(self):
        assert _challenge_detected({"challenge_detected": True}) is True

    def test_false_when_flag_absent(self):
        assert _challenge_detected({}) is False

    def test_false_when_flag_explicitly_false(self):
        assert _challenge_detected({"challenge_detected": False}) is False

    def test_truthy_non_bool_flag_counts(self):
        # bool() coercion: any truthy value on the flag counts as detected.
        assert _challenge_detected({"challenge_detected": "yes"}) is True


class TestChallengeEventsList:
    def test_status_blocked_detected(self):
        session = {"challenge_events": [{"status": "blocked"}]}
        assert _challenge_detected(session) is True

    def test_status_detected_detected(self):
        session = {"challenge_events": [{"status": "detected"}]}
        assert _challenge_detected(session) is True

    def test_status_pending_detected(self):
        session = {"challenge_events": [{"status": "pending"}]}
        assert _challenge_detected(session) is True

    def test_status_case_insensitive(self):
        session = {"challenge_events": [{"status": "BLOCKED"}]}
        assert _challenge_detected(session) is True

    def test_outcome_key_also_checked(self):
        session = {"challenge_events": [{"outcome": "detected"}]}
        assert _challenge_detected(session) is True

    def test_status_resolved_not_detected(self):
        session = {"challenge_events": [{"status": "resolved"}]}
        assert _challenge_detected(session) is False

    def test_status_passed_not_detected(self):
        session = {"challenge_events": [{"status": "passed"}]}
        assert _challenge_detected(session) is False

    def test_empty_events_list_not_detected(self):
        assert _challenge_detected({"challenge_events": []}) is False

    def test_no_challenge_events_key_not_detected(self):
        assert _challenge_detected({}) is False

    def test_any_matching_event_in_list_detected(self):
        session = {
            "challenge_events": [
                {"status": "resolved"},
                {"status": "pending"},
            ]
        }
        assert _challenge_detected(session) is True

    def test_status_missing_and_outcome_missing_is_not_detected(self):
        session = {"challenge_events": [{"kind": "recaptcha"}]}
        assert _challenge_detected(session) is False


class TestChallengeEventsMalformedInput:
    def test_non_list_challenge_events_is_not_detected(self):
        # Guarded by isinstance(events, list) -- a dict (or any non-list)
        # must not raise, and must be treated as "no challenge".
        session = {"challenge_events": {"status": "blocked"}}
        assert _challenge_detected(session) is False

    def test_non_dict_items_in_events_are_skipped_without_raising(self):
        session = {"challenge_events": ["blocked", 42, None, {"status": "blocked"}]}
        assert _challenge_detected(session) is True

    def test_all_non_dict_items_is_not_detected(self):
        session = {"challenge_events": ["blocked", 42, None]}
        assert _challenge_detected(session) is False

    def test_none_challenge_events_is_not_detected(self):
        session = {"challenge_events": None}
        assert _challenge_detected(session) is False


class TestChallengeDetectedEndToEndViaProbeSite:
    """Confirms _challenge_detected's result actually forces probe_site's
    stop_reason ahead of every budget check, per the documented precedence
    in hydra_aci/probe.py:197-216."""

    def test_challenge_flag_stops_probe_site_immediately(self):
        session = {
            "capabilities": [],
            "route_plan": {"route": None},
            "challenge_detected": True,
        }
        # Budgets are wide open -- only the challenge should stop the probe.
        budget = ProbeBudget(seconds=999.0, max_actions=999, max_requests=999)
        result = probe_site(
            "https://example.com",
            session,
            budget,
            elapsed_seconds=0.0,
            actions_attempted=0,
        )
        assert result.stop_reason == "challenge_detected"
        assert result.should_continue_browser is False

    def test_challenge_events_stop_probe_site(self):
        session = {
            "capabilities": [],
            "route_plan": {"route": None},
            "challenge_events": [{"status": "blocked", "kind": "recaptcha"}],
        }
        result = probe_site("https://example.com", session, ProbeBudget())
        assert result.stop_reason == "challenge_detected"

    def test_resolved_challenge_events_do_not_stop_probe_site(self):
        session = {
            "capabilities": [],
            "route_plan": {"route": None},
            "challenge_events": [{"status": "resolved", "kind": "recaptcha"}],
        }
        result = probe_site("https://example.com", session, ProbeBudget())
        assert result.stop_reason == "continue_browser_probe"
