from __future__ import annotations

from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest
from docx import Document
from streamlit.testing.v1 import AppTest

from phone_utils import normalize_phone_number

APP_FILE = Path(__file__).resolve().parents[1] / "app.py"


class MockResponse:
    status_code = 200
    ok = True

    def __init__(self, value):
        self.value = value

    def json(self):
        return self.value


def test_login_form_renders() -> None:
    app = AppTest.from_file(APP_FILE, default_timeout=20).run()
    assert not app.exception
    assert app.title[0].value == "Bulk Messages"
    assert [tab.label for tab in app.tabs] == ["Sign in", "Create account"]
    assert [widget.label for widget in app.text_input] == [
        "Email",
        "Password",
        "Email address",
        "Email address",
    ]
    assert [button.label for button in app.form_submit_button] == [
        "Sign in",
        "Create account",
        "Resend verification email",
    ]
    assert any(element.title == "How sign-up works" for element in app.info)
    assert all(element.value != "Backend" for element in app.subheader)
    assert all("127.0.0.1:8000" not in element.value for element in app.caption)


def test_create_account_submits_email_for_verification() -> None:
    def backend_mock(method, url, **kwargs):
        assert method == "POST"
        assert url.endswith("/auth/register")
        assert kwargs["json"] == {"email": "new-user@example.com"}
        response = MockResponse(
            {"message": "If this email can be registered, a verification link has been sent."}
        )
        response.status_code = 202
        return response

    app = AppTest.from_file(APP_FILE, default_timeout=20)
    with patch("requests.request", side_effect=backend_mock):
        app.run()
        app.text_input[2].set_value("new-user@example.com")
        app.form_submit_button[1].click().run()
    assert not app.exception
    assert any("verification link has been sent" in element.value for element in app.success)


def test_email_verification_page_sets_password_on_submit() -> None:
    def backend_mock(method, url, **kwargs):
        if url.endswith("/auth/verify-email"):
            assert kwargs["json"] == {
                "token": "test-verification-token",
                "password": "valid-long-password-123",
            }
            return MockResponse({"message": "Email verified. You can now sign in."})
        if url.endswith("/auth/me"):
            raise AssertionError("Email verification must not require login.")
        raise AssertionError(f"Unexpected API request: {method} {url}")

    app = AppTest.from_file(APP_FILE, default_timeout=20)
    app.query_params["verify"] = "test-verification-token"
    with patch("requests.request", side_effect=backend_mock):
        app.run()
        assert not app.exception
        app.text_input[0].set_value("valid-long-password-123")
        app.text_input[1].set_value("valid-long-password-123")
        app.form_submit_button[0].click().run()
    assert not app.exception
    assert app.success


def test_authenticated_device_contact_view_renders() -> None:
    def backend_mock(method, url, **kwargs):
        if url.endswith("/auth/me"):
            return MockResponse({"email": "admin@example.com"})
        if url.endswith("/contacts"):
            return MockResponse([])
        raise AssertionError(f"Unexpected API request: {method} {url}")

    app = AppTest.from_file(APP_FILE, default_timeout=20)
    app.session_state["backend_token"] = "test-token"
    with patch("requests.request", side_effect=backend_mock):
        app.run()
        assert not app.exception
        assert [tab.label for tab in app.tabs] == ["Chat", "Audience"]
        assert any(element.value == "Chat" for element in app.subheader)
        assert any(button.label == "Sign out" for button in app.button)
        app.segmented_control[0].set_value("Device contacts").run()
    assert not app.exception
    assert any(
        widget.label == "Country for local-format phone numbers"
        for widget in app.selectbox
    )
    assert any(
        "click Save selected contacts" in element.value
        for element in app.info
    )


def test_csv_contacts_are_saved_via_backend() -> None:
    stored_contacts = []
    import_payloads = []

    def backend_mock(method, url, **kwargs):
        if url.endswith("/auth/me"):
            return MockResponse({"email": "admin@example.com"})
        if url.endswith("/contacts") and method == "GET":
            return MockResponse(stored_contacts.copy())
        if url.endswith("/contacts/import") and method == "POST":
            payload = kwargs["json"]["contacts"]
            import_payloads.extend(payload)
            stored_contacts.extend(
                [
                    {
                        "id": index + 1,
                        **contact,
                        "sms_opted_in": contact["sms_opted_in"],
                        "updated_at": "2026-01-01T00:00:00Z",
                    }
                    for index, contact in enumerate(payload)
                ]
            )
            return MockResponse(
                {
                    "imported": len(payload),
                    "updated": 0,
                    "contacts": stored_contacts.copy(),
                }
            )
        raise AssertionError(f"Unexpected API request: {method} {url}")

    app = AppTest.from_file(APP_FILE, default_timeout=20)
    app.session_state["backend_token"] = "test-token"
    with patch("requests.request", side_effect=backend_mock):
        app.run()
        app.file_uploader[0].upload(
            "contacts.csv",
            b"phone,whatsapp_opted_in,sms_opted_in,first_name,order_id\n"
            b"+14155550123,true,true,Alex,A-104\n",
        ).run()
        assert not app.exception
        app.button[0].click().run()
    assert not app.exception
    assert import_payloads == [
        {
            "phone": "+14155550123",
            "name": "Alex",
            "opted_in": True,
            "sms_opted_in": True,
            "custom_fields": {"order_id": "A-104"},
        }
    ]


def test_xlsx_contacts_are_saved_without_rounding_phone_numbers() -> None:
    import_payloads = []
    excel_file = BytesIO()
    pd.DataFrame(
        {
            "phone": [233200445593],
            "whatsapp_opted_in": ["true"],
            "first_name": ["Ama"],
        }
    ).to_excel(excel_file, index=False)

    def backend_mock(method, url, **kwargs):
        if url.endswith("/auth/me"):
            return MockResponse({"email": "admin@example.com"})
        if url.endswith("/contacts") and method == "GET":
            return MockResponse([])
        if url.endswith("/contacts/import") and method == "POST":
            import_payloads.extend(kwargs["json"]["contacts"])
            return MockResponse({"imported": len(import_payloads), "updated": 0, "contacts": []})
        raise AssertionError(f"Unexpected API request: {method} {url}")

    app = AppTest.from_file(APP_FILE, default_timeout=20)
    app.session_state["backend_token"] = "test-token"
    with patch("requests.request", side_effect=backend_mock):
        app.run()
        app.file_uploader[0].upload("contacts.xlsx", excel_file.getvalue()).run()
        assert not app.exception
        app.button[0].click().run()

    assert not app.exception
    assert import_payloads == [
        {
            "phone": "+233200445593",
            "name": "Ama",
            "opted_in": True,
            "sms_opted_in": False,
            "custom_fields": {},
        }
    ]


def test_docx_contact_table_is_imported() -> None:
    import_payloads = []
    document = Document()
    document.add_table(rows=1, cols=1).cell(0, 0).text = "Unrelated table"
    table = document.add_table(rows=2, cols=3)
    for cell, value in zip(table.rows[0].cells, ("phone", "first_name", "whatsapp_opted_in")):
        cell.text = value
    for cell, value in zip(table.rows[1].cells, ("+233200445593", "Ama", "true")):
        cell.text = value
    word_file = BytesIO()
    document.save(word_file)

    def backend_mock(method, url, **kwargs):
        if url.endswith("/auth/me"):
            return MockResponse({"email": "admin@example.com"})
        if url.endswith("/contacts") and method == "GET":
            return MockResponse([])
        if url.endswith("/contacts/import") and method == "POST":
            import_payloads.extend(kwargs["json"]["contacts"])
            return MockResponse({"imported": len(import_payloads), "updated": 0, "contacts": []})
        raise AssertionError(f"Unexpected API request: {method} {url}")

    app = AppTest.from_file(APP_FILE, default_timeout=20)
    app.session_state["backend_token"] = "test-token"
    with patch("requests.request", side_effect=backend_mock):
        app.run()
        app.file_uploader[0].upload("contacts.docx", word_file.getvalue()).run()
        assert not app.exception
        app.button[0].click().run()

    assert not app.exception
    assert import_payloads == [
        {
            "phone": "+233200445593",
            "name": "Ama",
            "opted_in": True,
            "sms_opted_in": False,
            "custom_fields": {},
        }
    ]


def test_csv_phone_formats_are_normalized_before_save() -> None:
    assert normalize_phone_number("2.33E+11") == "2.33E+11"
    assert normalize_phone_number("+233200445593") == "+233200445593"
    assert normalize_phone_number("+233 20 044 5593") == "+233200445593"
    assert normalize_phone_number("+233 (20) 044-5593") == "+233200445593"
    assert normalize_phone_number("0200445593", region="GH") == "+233200445593"
    assert normalize_phone_number("02079460000", region="GB") == "+442079460000"
    assert normalize_phone_number("0044 207 946 0123") == "+442079460123"
    assert normalize_phone_number("+14155550123") == "+14155550123"


def test_csv_local_numbers_use_country_code_column() -> None:
    import_payloads = []

    def backend_mock(method, url, **kwargs):
        if url.endswith("/auth/me"):
            return MockResponse({"email": "admin@example.com"})
        if url.endswith("/contacts") and method == "GET":
            return MockResponse([])
        if url.endswith("/contacts/import") and method == "POST":
            import_payloads.extend(kwargs["json"]["contacts"])
            return MockResponse({"imported": len(import_payloads), "updated": 0, "contacts": []})
        raise AssertionError(f"Unexpected API request: {method} {url}")

    app = AppTest.from_file(APP_FILE, default_timeout=20)
    app.session_state["backend_token"] = "test-token"
    with patch("requests.request", side_effect=backend_mock):
        app.run()
        app.file_uploader[0].upload(
            "contacts.csv",
            b"phone,country_code,name\n"
            b"0200445593,GH,Ama\n"
            b"+442079460123,GH,Sam\n",
        ).run()
        assert not app.exception
        app.button[0].click().run()

    assert not app.exception
    assert [contact["phone"] for contact in import_payloads] == [
        "+233200445593",
        "+442079460123",
    ]
    assert all("country_code" not in contact["custom_fields"] for contact in import_payloads)


@pytest.mark.parametrize(
    ("channel", "expected_label", "expected_url"),
    [
        ("WhatsApp", "Open WhatsApp", "https://wa.me/14155550123?text=Hello%20there%21"),
        ("SMS", "Open SMS", "sms:+14155550123?body=Hello%20there%21"),
    ],
)
def test_phone_message_link_is_prepared_without_sending(
    channel: str,
    expected_label: str,
    expected_url: str,
) -> None:
    contact = {
        "id": 1,
        "phone": "+14155550123",
        "name": "Alex",
        "opted_in": True,
        "sms_opted_in": True,
        "custom_fields": {},
        "updated_at": "2026-01-01T00:00:00Z",
    }

    def backend_mock(method, url, **kwargs):
        if url.endswith("/auth/me"):
            return MockResponse({"email": "admin@example.com"})
        if url.endswith("/contacts"):
            return MockResponse([contact])
        raise AssertionError(f"Unexpected API request: {method} {url}")

    app = AppTest.from_file(APP_FILE, default_timeout=20)
    app.session_state["backend_token"] = "test-token"
    with patch("requests.request", side_effect=backend_mock):
        app.run()
        app.session_state["saved_contacts_editor"] = {
            "edited_rows": {0: {"selected": True}},
            "added_rows": [],
            "deleted_rows": [],
        }
        app.session_state["phone_message_channel"] = channel
        app.session_state["phone_message_text"] = "Hello there!"
        app.run()
    assert not app.exception
    assert [(link.label, link.url) for link in app.link_button] == [
        (expected_label, expected_url)
    ]


def test_same_message_can_be_prepared_for_multiple_recipients() -> None:
    contacts = [
        {
            "id": index,
            "phone": phone,
            "name": name,
            "opted_in": True,
            "sms_opted_in": True,
            "custom_fields": {},
            "updated_at": "2026-01-01T00:00:00Z",
        }
        for index, (phone, name) in enumerate(
            [("+14155550123", "Alex"), ("+442079460123", "Sam")],
            start=1,
        )
    ]

    def backend_mock(method, url, **kwargs):
        if url.endswith("/auth/me"):
            return MockResponse({"email": "admin@example.com"})
        if url.endswith("/contacts"):
            return MockResponse(contacts)
        raise AssertionError(f"Unexpected API request: {method} {url}")

    app = AppTest.from_file(APP_FILE, default_timeout=20)
    app.session_state["backend_token"] = "test-token"
    with patch("requests.request", side_effect=backend_mock):
        app.run()
        app.session_state["saved_contacts_editor"] = {
            "edited_rows": {
                0: {"selected": True},
                1: {"selected": True},
            },
            "added_rows": [],
            "deleted_rows": [],
        }
        app.session_state["phone_message_text"] = "Hello everyone!"
        app.run()
        assert not app.exception
        assert app.link_button[0].url == (
            "https://wa.me/14155550123?text=Hello%20everyone%21"
        )
        assert any("Recipient 1 of 2" in caption.value for caption in app.caption)
        next_button = next(button for button in app.button if button.label == "Next recipient")
        next_button.click().run()

    assert not app.exception
    assert app.link_button[0].url == (
        "https://wa.me/442079460123?text=Hello%20everyone%21"
    )
    assert any("Recipient 2 of 2" in caption.value for caption in app.caption)


def test_sms_link_is_not_available_without_sms_consent() -> None:
    contact = {
        "id": 1,
        "phone": "+14155550123",
        "name": "Alex",
        "opted_in": True,
        "sms_opted_in": False,
        "custom_fields": {},
        "updated_at": "2026-01-01T00:00:00Z",
    }

    def backend_mock(method, url, **kwargs):
        if url.endswith("/auth/me"):
            return MockResponse({"email": "admin@example.com"})
        if url.endswith("/contacts"):
            return MockResponse([contact])
        raise AssertionError(f"Unexpected API request: {method} {url}")

    app = AppTest.from_file(APP_FILE, default_timeout=20)
    app.session_state["backend_token"] = "test-token"
    with patch("requests.request", side_effect=backend_mock):
        app.run()
        app.session_state["saved_contacts_editor"] = {
            "edited_rows": {0: {"selected": True}},
            "added_rows": [],
            "deleted_rows": [],
        }
        app.session_state["phone_message_channel"] = "SMS"
        app.session_state["phone_message_text"] = "Hello there!"
        app.run()
    assert not app.exception
    assert not app.link_button
    assert any("do not have saved SMS consent" in warning.value for warning in app.warning)
