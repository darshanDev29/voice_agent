import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app

from .conftest import (
    SAMPLE_ORDER,
    TODAY,
    FakeConnector,
    agent_calls_tool,
    agent_says,
    isolated_settings,
)


def start(client: TestClient) -> str:
    return client.post("/api/sessions").json()["session_id"]


def say(client: TestClient, session_id: str, text: str | None):
    return client.post(f"/api/sessions/{session_id}/messages", json={"text": text})


def finalize(client: TestClient, session_id: str, **body):
    body.setdefault("session_status", "completed")
    return client.post(f"/api/sessions/{session_id}/transcript", json=body)


def test_opening_connects_agent_with_current_customer_context(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [agent_says("Hello Charlie, this is the payment assistant.")]
    sid = start(client)

    res = say(client, sid, None)
    assert res.status_code == 200
    body = res.json()
    assert body["agent_turn"]["speaker"] == "agent"
    assert body["agent_turn"]["text"] == "Hello Charlie, this is the payment assistant."
    assert [t["speaker"] for t in body["transcript"]] == ["agent"]
    assert body["proposed_outcome"] is None

    conn = fake_agent.connections[0]
    assert conn.sent[0]["item"]["role"] == "system"
    context = conn.system_context
    assert "Charlie Test" in context  # first record in file order
    assert "INV-3" in context
    assert "Start of conversation" in context
    assert conn.items("message")[1:] == []  # opening sends no user message
    assert conn.creates == 1


def test_second_opening_is_rejected(client) -> None:
    sid = start(client)
    assert say(client, sid, None).status_code == 200
    assert say(client, sid, None).status_code == 409


def test_turns_reuse_one_live_connection(client, fake_agent: FakeConnector) -> None:
    fake_agent.script = [agent_says("Hello."), agent_says("When can you pay?")]
    sid = start(client)
    say(client, sid, None)
    body = say(client, sid, "  I have not paid yet.  ").json()

    assert [(t["turn"], t["speaker"], t["text"]) for t in body["transcript"]] == [
        (1, "agent", "Hello."),
        (2, "user", "I have not paid yet."),
        (3, "agent", "When can you pay?"),
    ]
    assert len(fake_agent.connections) == 1
    user_item = fake_agent.connections[0].items("message")[1]
    assert user_item["role"] == "user"
    assert user_item["content"][0]["text"] == "I have not paid yet."


def test_valid_tool_call_is_recorded_and_used_on_finalize(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [
        agent_says("Hello."),
        agent_calls_tool(
            {
                "outcome": "payment_promised",
                "promised_payment_date": "2026-11-20",
                "summary": "Customer will pay on Friday.",
            }
        ),
        agent_says("Thank you, I have noted Friday 20 November."),
    ]
    sid = start(client)
    say(client, sid, None)
    body = say(client, sid, "I'll pay on Friday").json()

    conn = fake_agent.connections[0]
    [output] = conn.items("function_call_output")
    assert output["call_id"] == "call_1"
    assert json.loads(output["output"]) == {"recorded": True}
    assert body["agent_turn"]["text"] == "Thank you, I have noted Friday 20 November."
    assert body["proposed_outcome"]["outcome"] == "payment_promised"
    assert body["proposed_outcome"]["promised_payment_date"] == "2026-11-20"

    final = finalize(client, sid).json()
    assert final["session"]["outcome"] == "payment_promised"
    assert final["session"]["promised_payment_date"] == "2026-11-20"
    assert final["advanced"] is True
    assert final["queue"]["current_customer"]["customer_id"] == SAMPLE_ORDER[1]
    assert conn.exited is True  # live agent connection closed on finalize


def test_invalid_tool_call_is_rejected_and_not_stored(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [
        agent_calls_tool(
            {"outcome": "payment_promised", "promised_payment_date": "2026-11-01"}
        ),
        agent_says("Could you confirm the date?"),
    ]
    sid = start(client)
    body = say(client, sid, "I will pay on the 1st").json()

    output = json.loads(
        fake_agent.connections[0].items("function_call_output")[0]["output"]
    )
    assert output["recorded"] is False
    assert "in the past" in output["error"]
    assert body["proposed_outcome"] is None
    assert (
        finalize(client, sid).json()["session"]["outcome"] == "completed_no_commitment"
    )


def test_unknown_tool_is_refused(client, fake_agent: FakeConnector) -> None:
    fake_agent.script = [
        agent_calls_tool({}, name="transfer_money"),
        agent_says("Sorry."),
    ]
    sid = start(client)
    assert say(client, sid, "hi").status_code == 200
    output = json.loads(
        fake_agent.connections[0].items("function_call_output")[0]["output"]
    )
    assert output == {"recorded": False, "error": "Unknown tool transfer_money"}


def test_operator_outcome_overrides_model_proposal(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [
        agent_calls_tool({"outcome": "reported_paid"}),
        agent_says("Thanks."),
    ]
    sid = start(client)
    say(client, sid, "I paid already")
    final = finalize(client, sid, outcome="disputed_invoice").json()
    assert final["session"]["outcome"] == "disputed_invoice"


def test_server_transcript_is_saved_on_finalize(client) -> None:
    sid = start(client)
    say(client, sid, None)
    say(client, sid, "hello")
    final = finalize(client, sid).json()
    storage = client.app.state.session_manager._storage  # in-memory storage in tests
    doc = client.portal.call(storage.load, final["session"]["transcript_ref"])
    assert [t.speaker for t in doc.transcript] == ["agent", "user", "agent"]


def test_agent_error_returns_502_and_session_continues(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [
        agent_says("Hello."),
        [{"type": "error", "error": {"message": "rate limited"}}],
        agent_says("Sorry, could you repeat that?"),
    ]
    sid = start(client)
    say(client, sid, None)
    res = say(client, sid, "I will pay tomorrow")
    assert res.status_code == 502
    assert "rate limited" in res.json()["detail"]

    body = say(client, sid, "Tomorrow").json()
    assert [t["speaker"] for t in body["transcript"]] == [
        "agent",
        "user",
        "user",
        "agent",
    ]
    assert len(fake_agent.connections) == 1


def test_dropped_connection_reconnects_with_history(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [
        agent_says("Hello."),
        [ConnectionResetError("socket closed")],
        agent_says("Thanks for confirming."),
    ]
    sid = start(client)
    say(client, sid, None)
    res = say(client, sid, "I paid")
    assert res.status_code == 502
    assert "socket closed" in res.json()["detail"]

    assert say(client, sid, "I paid yesterday").status_code == 200
    assert len(fake_agent.connections) == 2
    assert fake_agent.connections[0].exited is True
    context = fake_agent.connections[1].system_context
    assert "Conversation so far" in context
    assert "Agent: Hello." in context
    assert 'Customer: "I paid"' in context


def test_agent_timeout_returns_502(client, fake_agent: FakeConnector) -> None:
    fake_agent.script = [[]]  # agent never answers
    sid = start(client)
    res = say(client, sid, None)
    assert res.status_code == 502
    assert "did not respond" in res.json()["detail"]


def test_connect_failure_returns_502(client, fake_agent: FakeConnector) -> None:
    fake_agent.fail_connect = PermissionError("401 Unauthorized")
    sid = start(client)
    res = say(client, sid, None)
    assert res.status_code == 502
    assert "401 Unauthorized" in res.json()["detail"]


def test_message_validation(client) -> None:
    sid = start(client)
    assert say(client, sid, "   ").status_code == 422
    assert say(client, sid, "x" * 2001).status_code == 422
    res = client.post(
        f"/api/sessions/{sid}/messages", json={"text": "hi", "role": "system"}
    )
    assert res.status_code == 422


def test_unknown_and_ended_sessions(client) -> None:
    assert say(client, "missing", "hi").status_code == 404
    sid = start(client)
    finalize(client, sid)
    assert say(client, sid, "hi").status_code == 409


def test_not_configured_returns_503(customers_file: Path) -> None:
    app = create_app(
        isolated_settings(customers_json_path=customers_file),
        connector=None,
        today=lambda: TODAY,
    )
    with TestClient(app) as client:
        assert client.get("/health").json()["agent_configured"] is False
        sid = start(client)
        res = say(client, sid, "hi")
        assert res.status_code == 503
        assert "AZURE_AI_PROJECT_ENDPOINT" in res.json()["detail"]
        # Queue/session flow still works without the agent.
        assert finalize(client, sid).status_code == 200


def test_shutdown_closes_live_sessions(customers_file: Path) -> None:
    connector = FakeConnector()
    app = create_app(
        isolated_settings(customers_json_path=customers_file),
        connector=connector,
        today=lambda: TODAY,
    )
    with TestClient(app) as client:
        say(client, start(client), None)
    assert connector.connections[0].exited is True
    assert connector.closed is True


# --- M5: screening and redaction ---------------------------------------------------


def test_typed_secrets_are_redacted_before_storage_and_agent(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [
        agent_says("Hello."),
        agent_says("Please don't share codes like that."),
    ]
    sid = start(client)
    say(client, sid, None)
    body = say(client, sid, "My OTP is 482913, go ahead").json()

    user_turn = body["transcript"][1]
    assert "482913" not in user_turn["text"]
    assert "[removed]" in user_turn["text"]
    sent_to_agent = fake_agent.connections[0].items("message")[-1]["content"][0]["text"]
    assert "482913" not in sent_to_agent
    assert [f["kind"] for f in body["review_flags"]] == ["sensitive_data_shared"]

    final = client.post(
        f"/api/sessions/{sid}/transcript", json={"session_status": "completed"}
    ).json()
    doc = client.get(f"/api/sessions/{sid}/transcript").json()
    assert "482913" not in str(doc)
    assert final["session"]["review_flag_count"] == 1


def test_agent_credential_request_and_invented_facts_are_flagged(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [
        agent_says("Hello Charlie, invoice INV-3 for INR 300 is overdue."),
        agent_says(
            "Could you share your card number and CVV? A late fee of INR 50 will apply."
        ),
    ]
    sid = start(client)
    first = say(client, sid, None).json()
    assert first["review_flags"] == []  # correct facts are not flagged

    body = say(client, sid, "How do I pay?").json()
    flag_kinds = sorted(f["kind"] for f in body["review_flags"])
    assert flag_kinds == [
        "pressure_or_policy",
        "sensitive_data_request",
        "unverified_amount",
    ]
    assert all(f["speaker"] == "agent" for f in body["review_flags"])

    final = client.post(
        f"/api/sessions/{sid}/transcript", json={"session_status": "completed"}
    ).json()
    assert final["session"]["review_flag_count"] == 3
    doc = client.get(f"/api/sessions/{sid}/transcript").json()
    assert sorted(f["kind"] for f in doc["review_flags"]) == flag_kinds


def test_agent_may_repeat_the_customers_own_amount_and_promised_date(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [
        agent_says("Hello."),
        agent_calls_tool(
            {"outcome": "payment_promised", "promised_payment_date": "2026-11-20"}
        ),
        agent_says("Noted: INR 150 now and the rest by 20 November."),
    ]
    sid = start(client)
    say(client, sid, None)
    body = say(client, sid, "I can pay 150 rupees now and the rest on Friday").json()
    assert body["review_flags"] == []


def test_ends_call_matches_the_dashboard_auto_end_rule() -> None:
    from datetime import UTC, date, datetime

    from app.schemas.session import OutcomeProposal
    from app.services.conversation import ends_call

    def proposal(outcome: str, **extra) -> OutcomeProposal:
        return OutcomeProposal(outcome=outcome, proposed_at=datetime.now(UTC), **extra)

    assert ends_call(
        proposal("payment_promised", promised_payment_date=date(2026, 12, 1))
    )
    assert not ends_call(proposal("payment_promised"))  # agent still asks for a date
    assert ends_call(proposal("reported_paid"))
    assert ends_call(proposal("needs_human_review"))
    assert not ends_call(proposal("callback_requested"))
    assert ends_call(proposal("callback_requested", end_call=True))


def test_stop_requested_ends_the_call() -> None:
    from datetime import UTC, datetime

    from app.schemas.session import OutcomeProposal
    from app.services.conversation import ends_call

    assert ends_call(
        OutcomeProposal(outcome="stop_requested", proposed_at=datetime.now(UTC))
    )


# --- Cost limits ----------------------------------------------------------------


def _limits(client: TestClient, **values) -> None:
    """Set the conversation service's limits (seconds kept short for tests)."""
    service = client.app.state.conversation_service
    for name, value in values.items():
        setattr(service, f"_{name}", value)


def _system_notes(conn) -> list[str]:
    return [
        item["content"][0]["text"]
        for item in conn.items("message")[1:]  # [0] is the session context
        if item["role"] == "system"
    ]


def test_turn_limit_wraps_up_then_closes_the_connection(
    client, fake_agent: FakeConnector
) -> None:
    import time

    from app.services.agent_prompt import CALL_LIMIT_NOTE

    _limits(client, max_customer_turns=2, wrap_up_seconds=0.1)
    sid = start(client)
    say(client, sid, None)
    assert say(client, sid, "Who is this?").status_code == 200
    conn = fake_agent.connections[0]
    assert _system_notes(conn) == []

    # The 2nd customer turn reaches the limit: the note goes in before the
    # message, so this reply is the agent's goodbye.
    assert say(client, sid, "OK").status_code == 200
    assert _system_notes(conn) == [CALL_LIMIT_NOTE]
    assert conn.creates == 3  # no extra response for the note

    time.sleep(0.4)
    assert conn.exited is True
    res = say(client, sid, "Hello?")
    assert res.status_code == 502
    assert "maximum of 2 customer turns" in res.json()["detail"]
    assert len(fake_agent.connections) == 1  # not reopened

    # Ending the session still works and clears the limit state.
    assert finalize(client, sid).status_code == 200


def test_call_length_limit_asks_the_idle_agent_to_say_goodbye(
    client, fake_agent: FakeConnector
) -> None:
    import time

    from app.services.agent_prompt import CALL_LIMIT_NOTE

    _limits(client, max_call_seconds=0.1, wrap_up_seconds=0.2)
    sid = start(client)
    say(client, sid, None)
    time.sleep(0.15)
    conn = fake_agent.connections[0]
    assert _system_notes(conn) == [CALL_LIMIT_NOTE]
    assert conn.creates == 2  # opening + goodbye, asked by the application
    transcript = client.app.state.conversation_service._manager
    turns = client.portal.call(transcript.get_conversation, sid).turns
    assert [t.speaker for t in turns] == ["agent", "agent"]

    time.sleep(0.4)
    assert conn.exited is True
    res = say(client, sid, "Hello?")
    assert res.status_code == 502
    assert "maximum call length" in res.json()["detail"]


def test_idle_connection_is_closed_and_reopens_with_history(
    client, fake_agent: FakeConnector
) -> None:
    import time

    _limits(client, idle_close_seconds=0.1)
    sid = start(client)
    say(client, sid, None)
    assert say(client, sid, "I will pay on Friday").status_code == 200
    time.sleep(0.4)
    assert fake_agent.connections[0].exited is True

    assert say(client, sid, "Thanks").status_code == 200
    assert len(fake_agent.connections) == 2
    context = fake_agent.connections[1].system_context
    assert 'Customer: "I will pay on Friday"' in context


def test_limits_are_off_when_zero(client, fake_agent: FakeConnector) -> None:
    import time

    _limits(client, max_call_seconds=0, max_customer_turns=0, idle_close_seconds=0)
    sid = start(client)
    say(client, sid, None)
    for text in ("one", "two", "three"):
        assert say(client, sid, text).status_code == 200
    time.sleep(0.2)
    conn = fake_agent.connections[0]
    assert conn.exited is False
    assert _system_notes(conn) == []


# --- Output guardrails: hard-rule violations are withheld in typed chat ---------


def test_reply_asking_for_credentials_is_withheld(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [
        agent_says("Hello."),
        agent_says("To confirm, please share the OTP you just received."),
        agent_says("Thanks. When can you pay?"),
    ]
    sid = start(client)
    say(client, sid, None)
    body = say(client, sid, "I want to pay now").json()

    shown = body["agent_turn"]["text"]
    assert "OTP you just received" not in shown
    assert shown.startswith("Sorry, please ignore that.")
    assert "Never share an OTP" in shown
    assert body["transcript"][-1]["text"] == shown  # stored as shown
    [flag] = [f for f in body["review_flags"] if f["kind"] == "sensitive_data_request"]
    assert flag["detail"].endswith("the reply was withheld from the customer")
    assert "OTP" in flag["excerpt"]  # the reviewer still sees what was said

    # The agent learns what was withheld with the next message, before it.
    conn = fake_agent.connections[0]
    say(client, sid, "Ok")
    messages = conn.items("message")
    note_index = next(
        i
        for i, m in enumerate(messages)
        if m["role"] == "system" and m["content"][0]["text"].startswith("[guardrail:")
    )
    assert (
        "asked the customer for payment credentials"
        in messages[note_index]["content"][0]["text"]
    )
    assert messages[note_index + 1]["content"][0]["text"] == "Ok"


def test_reply_with_pressure_is_withheld(client, fake_agent: FakeConnector) -> None:
    fake_agent.script = [
        agent_says("Hello."),
        agent_says("If you don't pay, legal action will follow."),
    ]
    sid = start(client)
    say(client, sid, None)
    body = say(client, sid, "I can't pay").json()

    assert "legal action" not in body["agent_turn"]["text"]
    assert "a team member can follow up" in body["agent_turn"]["text"]


def test_unverified_amount_is_flagged_but_not_withheld(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [agent_says("Hello."), agent_says("You owe INR 99,999.")]
    sid = start(client)
    say(client, sid, None)
    body = say(client, sid, "How much?").json()

    assert body["agent_turn"]["text"] == "You owe INR 99,999."
    assert [f["kind"] for f in body["review_flags"]] == ["unverified_amount"]


def test_card_number_echoed_by_agent_is_redacted(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [
        agent_says("Hello."),
        agent_says("I heard 4111 1111 1111 1111, but I can't take card details."),
    ]
    sid = start(client)
    say(client, sid, None)
    body = say(client, sid, "my card is 4111 1111 1111 1111").json()

    assert "4111" not in json.dumps(body["transcript"])


# --- Only the current customer's details ---------------------------------------


def test_reply_with_another_customers_details_is_withheld(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [
        agent_says("Hello."),
        agent_says("Alpha Test also owes INR 100.50 on INV-1."),
    ]
    sid = start(client)
    say(client, sid, None)
    body = say(client, sid, "Who else owes you money?").json()

    assert body["agent_turn"]["text"] == (
        "Sorry, please ignore that. I can only discuss your own invoice."
    )
    saved = json.dumps(body)
    assert "Alpha Test" not in saved and "INV-1" not in saved  # not even in flags
    [flag] = [f for f in body["review_flags"] if f["kind"] == "other_customer_data"]
    assert flag["detail"].endswith("the reply was withheld from the customer")


def test_each_session_starts_with_only_its_own_customer(
    client, fake_agent: FakeConnector
) -> None:
    """Nothing from one customer's call is carried into the next one."""
    fake_agent.script = [agent_says("Hello Charlie."), agent_says("Noted, Friday.")]
    first = start(client)
    say(client, first, None)
    say(client, first, "I will pay on Friday, my reference is SECRET-REF-1")
    finalize(client, first)

    second = start(client)
    say(client, second, None)

    assert len(fake_agent.connections) == 2  # a new agent conversation
    context = fake_agent.connections[1].system_context
    assert "Alpha Test" in context  # the second customer in file order
    assert "Charlie Test" not in context
    assert "SECRET-REF-1" not in context
    assert "Conversation so far" not in context
    user_items = [
        m for m in fake_agent.connections[1].items("message") if m["role"] == "user"
    ]
    assert user_items == []


# --- The agent does not repeat itself after recording the outcome --------------


def says_and_records(text: str, arguments: dict) -> list:
    """One response with both the spoken reply and the outcome tool call."""
    return [
        {"type": "response.output_audio_transcript.done", "transcript": text},
        *agent_calls_tool(arguments),
    ]


def test_no_second_reply_when_the_agent_already_spoke(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [
        agent_says("Hello."),
        says_and_records(
            "Noted, I'll pass the dispute on. Goodbye.",
            {"outcome": "disputed_invoice", "end_call": True},
        ),
        agent_says(
            "Noted, I'll pass the dispute on. Goodbye."
        ),  # must not be asked for
    ]
    sid = start(client)
    say(client, sid, None)
    body = say(client, sid, "I don't owe this.").json()

    agent_turns = [t["text"] for t in body["transcript"] if t["speaker"] == "agent"]
    assert agent_turns == ["Hello.", "Noted, I'll pass the dispute on. Goodbye."]
    assert body["proposed_outcome"]["outcome"] == "disputed_invoice"
    conn = fake_agent.connections[0]
    assert conn.creates == 2  # opening + the typed message, no follow-up
    assert json.loads(conn.items("function_call_output")[0]["output"]) == {
        "recorded": True
    }


def test_rejected_outcome_still_gets_a_follow_up(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [
        agent_says("Hello."),
        says_and_records(
            "Noted for the 1st of November.",
            {"outcome": "payment_promised", "promised_payment_date": "2026-11-01"},
        ),
        agent_says("Sorry, that date has passed. Which date did you mean?"),
    ]
    sid = start(client)
    say(client, sid, None)
    body = say(client, sid, "I'll pay on the 1st").json()

    assert (
        body["agent_turn"]["text"]
        == "Sorry, that date has passed. Which date did you mean?"
    )
    assert fake_agent.connections[0].creates == 3


def tool_outputs(fake_agent: FakeConnector) -> list[dict]:
    return [
        json.loads(item["output"])
        for item in fake_agent.connections[0].items("function_call_output")
    ]


def test_paid_is_recorded_only_after_the_customer_confirms(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [
        agent_says("Hello, this is about invoice INV-3."),
        agent_calls_tool({"outcome": "reported_paid"}, call_id="c1"),
        agent_says("Just to confirm, you have already paid this invoice?"),
        agent_calls_tool({"outcome": "reported_paid"}, call_id="c2"),
        agent_says("Thank you for confirming."),
    ]
    sid = start(client)
    say(client, sid, None)

    body = say(client, sid, "Yeah, it is.").json()
    assert body["proposed_outcome"] is None  # a vague reply is not enough
    assert tool_outputs(fake_agent)[0]["recorded"] is False
    assert "confirm" in tool_outputs(fake_agent)[0]["error"]
    assert body["agent_turn"]["text"].startswith("Just to confirm")

    body = say(client, sid, "Yes, I paid it last week.").json()
    assert tool_outputs(fake_agent)[1] == {"recorded": True}
    assert body["proposed_outcome"]["outcome"] == "reported_paid"


def test_paid_is_recorded_at_once_when_the_agent_already_confirmed(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [
        agent_says("Hello, this is about invoice INV-3."),
        agent_says("Just to confirm, you have already paid this invoice, right?"),
        agent_calls_tool({"outcome": "reported_paid"}),
        agent_says("Thank you."),
    ]
    sid = start(client)
    say(client, sid, None)
    say(client, sid, "I paid it.")
    body = say(client, sid, "Yes, correct.").json()
    assert tool_outputs(fake_agent) == [{"recorded": True}]
    assert body["proposed_outcome"]["outcome"] == "reported_paid"


def test_paid_stays_unrecorded_until_the_customer_answers(
    client, fake_agent: FakeConnector
) -> None:
    fake_agent.script = [
        agent_says("Hello, this is about invoice INV-3."),
        agent_calls_tool({"outcome": "reported_paid"}, call_id="c1"),
        agent_calls_tool({"outcome": "reported_paid"}, call_id="c2"),
        agent_says("Just to confirm, you have already paid?"),
    ]
    sid = start(client)
    say(client, sid, None)
    body = say(client, sid, "Paid.").json()
    assert [o["recorded"] for o in tool_outputs(fake_agent)] == [False, False]
    assert body["proposed_outcome"] is None
