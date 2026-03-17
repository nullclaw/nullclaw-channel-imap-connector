from imap_connector.external_plugin import (
    ImapConnectorPlugin,
    ReplyContext,
    decode_reply_target,
    encode_reply_target,
    extract_subject_and_body,
    normalize_target_recipient,
    reply_subject_for,
)


def test_reply_target_roundtrip() -> None:
    encoded = encode_reply_target(
        ReplyContext(
            recipient="user@example.com",
            subject="Re: Hello",
            in_reply_to="<msg@example.com>",
            references="<msg@example.com>",
        )
    )

    decoded = decode_reply_target(encoded)
    assert decoded is not None
    assert decoded.recipient == "user@example.com"
    assert decoded.subject == "Re: Hello"


def test_extract_subject_and_body() -> None:
    subject, body = extract_subject_and_body("Subject: Demo\nHello")
    assert subject == "Demo"
    assert body == "Hello"


def test_normalize_target_recipient() -> None:
    assert normalize_target_recipient("mailto:User@example.com") == "user@example.com"
    assert normalize_target_recipient("email:user@example.com") == "user@example.com"


def test_reply_subject_prefix() -> None:
    assert reply_subject_for("Status") == "Re: Status"
    assert reply_subject_for("Re: Status") == "Re: Status"


def test_send_suppresses_no_reply() -> None:
    plugin = ImapConnectorPlugin()
    plugin.runtime_name = "imap_connector"
    plugin.account_id = "default"

    result = plugin.send(
        {
            "runtime": {"name": "imap_connector", "account_id": "default"},
            "message": {"target": "email:user@example.com", "text": "[NO_REPLY] internal", "stage": "final"},
        }
    )

    assert result["accepted"] is True
    assert result["suppressed"] is True
