from __future__ import annotations

import os
import re
from typing import Any
from urllib.parse import quote
from zipfile import BadZipFile

import pandas as pd
import phonenumbers
import requests
import streamlit as st
from docx import Document
from docx.opc.exceptions import PackageNotFoundError
from openpyxl.utils.exceptions import InvalidFileException
from streamlit.errors import StreamlitSecretNotFoundError
from xlrd.biffh import XLRDError

from phone_utils import normalize_phone_number


PHONE_PATTERN = re.compile(r"^\+[1-9]\d{7,14}$")
REQUEST_TIMEOUT = (5, 30)

def get_setting(name: str, default: str = "") -> str:
    try:
        value = st.secrets.get(name, "")
    except StreamlitSecretNotFoundError:
        value = ""
    return str(value or os.getenv(name.upper(), default)).strip()


def normalize_consent(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if pd.isna(value):
        return False
    return str(value).strip().lower() in {"true", "1", "yes", "y", "opted-in"}


def advance_message_recipient(
    state_key: str,
    recipient_ids: list[int],
    current_id: int,
    step: int,
) -> None:
    current_index = recipient_ids.index(current_id)
    st.session_state[state_key] = recipient_ids[
        (current_index + step) % len(recipient_ids)
    ]


def parse_contact_upload(frame: pd.DataFrame) -> tuple[list[dict[str, Any]], pd.DataFrame, str | None]:
    columns = {str(column).strip().lower(): column for column in frame.columns}
    phone_column = columns.get("phone")
    country_code_column = columns.get("country_code")
    whatsapp_consent_column = columns.get("whatsapp_opted_in") or columns.get("opted_in")
    sms_consent_column = columns.get("sms_opted_in")
    if phone_column is None:
        return [], pd.DataFrame(), "CSV must include a `phone` column."

    name_column = columns.get("name") or columns.get("first_name")
    consent_columns = {
        column
        for column in (whatsapp_consent_column, sms_consent_column)
        if column is not None
    }
    custom_columns = [
        column
        for column in frame.columns
        if column not in {phone_column, country_code_column, name_column, *consent_columns}
    ]
    valid: list[dict[str, Any]] = []
    excluded: list[dict[str, str]] = []
    seen: set[str] = set()
    for _, row in frame.iterrows():
        raw_phone = str(row[phone_column]).strip()
        region = str(row[country_code_column]).strip().upper() if country_code_column else ""
        international = raw_phone.lstrip().startswith("+") or raw_phone.lstrip().startswith("00")
        if region and not international and (
            len(region) != 2 or not region.isalpha() or not phonenumbers.country_code_for_region(region)
        ):
            excluded.append(
                {
                    "phone": raw_phone,
                    "reason": "country_code must be a valid ISO 2-letter country code (for example, GH)",
                }
            )
            continue
        phone = normalize_phone_number(raw_phone, region=region or None)
        if not phone:
            excluded.append({"phone": "", "reason": "Missing phone number"})
            continue
        if not PHONE_PATTERN.fullmatch(phone):
            excluded.append({"phone": raw_phone, "reason": "Phone must use E.164 format"})
            continue
        if phone in seen:
            excluded.append({"phone": phone, "reason": "Duplicate phone number"})
            continue
        seen.add(phone)
        name = str(row[name_column]).strip() if name_column is not None else ""
        custom_fields = {
            str(column): str(row[column]).strip()
            for column in custom_columns
            if not pd.isna(row[column]) and str(row[column]).strip()
        }
        valid.append(
            {
                "phone": phone,
                "name": name,
                "opted_in": (
                    normalize_consent(row[whatsapp_consent_column])
                    if whatsapp_consent_column is not None
                    else False
                ),
                "sms_opted_in": (
                    normalize_consent(row[sms_consent_column])
                    if sms_consent_column is not None
                    else False
                ),
                "custom_fields": custom_fields,
            }
        )
    return valid, pd.DataFrame(excluded), None


def read_contact_file(uploaded_file: Any) -> pd.DataFrame:
    file_name = uploaded_file.name.lower()
    if file_name.endswith(".csv"):
        return pd.read_csv(uploaded_file, dtype=str, keep_default_na=False)
    if file_name.endswith(".docx"):
        document = Document(uploaded_file)
        for table in document.tables:
            if not table.rows:
                continue
            headers = [cell.text.strip() for cell in table.rows[0].cells]
            if not any(header.lower() == "phone" for header in headers):
                continue
            rows = [
                [cell.text.strip() for cell in row.cells]
                for row in table.rows[1:]
            ]
            return pd.DataFrame(rows, columns=headers)
        raise ValueError("Word document must contain a table with a `phone` column header.")
    return pd.read_excel(
        uploaded_file,
        dtype=str,
        keep_default_na=False,
        sheet_name=0,
    )


def backend_request(
    method: str,
    path: str,
    *,
    token: str | None = None,
    **kwargs: Any,
) -> requests.Response:
    headers = dict(kwargs.pop("headers", {}))
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return requests.request(
        method,
        f"{BACKEND_URL}{path}",
        headers=headers,
        timeout=REQUEST_TIMEOUT,
        **kwargs,
    )


def show_api_error(response: requests.Response) -> None:
    try:
        detail = response.json().get("detail", "The backend request failed.")
    except ValueError:
        detail = "The backend returned an unreadable response."
    st.error(f"Backend error ({response.status_code}): {detail}")


_DEVICE_CONTACTS_PICKER = st.components.v2.component(
    "device_contacts_picker",
    html="""
    <button id="pick-device-contacts" type="button">Choose contacts on this device</button>
    <p id="device-contacts-status" aria-live="polite"></p>
    """,
    js="""
    export default function (component) {
      const { parentElement, setTriggerValue } = component
      const button = parentElement.querySelector("#pick-device-contacts")
      const status = parentElement.querySelector("#device-contacts-status")
      if (!button || !status) return

      const contactsApi = navigator.contacts
      if (!contactsApi || typeof contactsApi.select !== "function") {
        button.disabled = true
        status.textContent = "This browser does not support device contact selection. Use the CSV option instead."
        return
      }

      button.disabled = false
      button.onclick = async () => {
        try {
          const chosen = await contactsApi.select(["name", "tel"], { multiple: true })
          const entries = chosen.flatMap(contact => {
            const names = Array.isArray(contact.name) ? contact.name : []
            const phones = Array.isArray(contact.tel) ? contact.tel : []
            return phones.map(phone => ({ name: names[0] ?? "", phone }))
          })
          status.textContent = "Selection received. Review the contacts in the app, then click Save selected contacts."
          setTriggerValue("picked", entries)
        } catch (error) {
          if (error?.name === "AbortError") {
            status.textContent = "No contacts selected."
            return
          }
          setTriggerValue("picker_error", String(error?.message ?? error))
        }
      }
    }
    """,
)


def device_contacts_picker(*, key: str):
    return _DEVICE_CONTACTS_PICKER(
        key=key,
        data={},
        on_picked_change=lambda: None,
        on_picker_error_change=lambda: None,
    )


st.set_page_config(
    page_title="Bulk Messages",
    page_icon=":material/mark_unread_chat_alt:",
    layout="wide",
)

BACKEND_URL = get_setting("backend_url", "http://127.0.0.1:8000").rstrip("/")
st.session_state.setdefault("backend_token", "")
st.session_state.setdefault("contact_upload_preview", None)
st.session_state.setdefault("device_contact_candidates", None)
st.session_state.setdefault("device_contact_batch", 0)

st.title("Bulk Messages")
st.caption("Choose saved contacts, prepare a WhatsApp or SMS message, and confirm each send on your phone.")

verification_token = st.query_params.get("verify")
if verification_token:
    st.subheader("Complete your account")
    st.caption("Choose a password to finish verifying your email and activate your account.")
    with st.form("complete_signup_form"):
        verification_password = st.text_input(
            "Create password",
            type="password",
            key="verification_password",
            help="Use at least 12 characters.",
        )
        verification_password_confirm = st.text_input(
            "Confirm password",
            type="password",
            key="verification_password_confirm",
        )
        complete_signup_clicked = st.form_submit_button(
            "Verify email and create account",
            type="primary",
        )
    if complete_signup_clicked:
        if verification_password != verification_password_confirm:
            st.error("The passwords do not match.")
        elif len(verification_password) < 12:
            st.error("Use a password with at least 12 characters.")
        else:
            try:
                verification_response = backend_request(
                    "POST",
                    "/auth/verify-email",
                    json={
                        "token": verification_token,
                        "password": verification_password,
                    },
                )
            except requests.RequestException as exc:
                st.error(f"Could not verify the email because the backend is unavailable: {exc}")
            else:
                if verification_response.ok:
                    del st.query_params["verify"]
                    st.success(
                        verification_response.json().get(
                            "message",
                            "Email verified. You can now sign in.",
                        )
                    )
                else:
                    show_api_error(verification_response)

if not st.session_state.backend_token:
    sign_in_tab, create_account_tab = st.tabs(["Sign in", "Create account"])

    with sign_in_tab:
        st.subheader("Sign in to your account")
        st.caption("Already registered? Use your verified email and password.")
        with st.form("login_form"):
            email = st.text_input("Email", autocomplete="username")
            password = st.text_input("Password", type="password", autocomplete="current-password")
            login_clicked = st.form_submit_button("Sign in", type="primary")
        if login_clicked:
            try:
                response = backend_request(
                    "POST",
                    "/auth/login",
                    json={"email": email, "password": password},
                )
            except requests.RequestException as exc:
                st.error(f"Could not connect to the backend at {BACKEND_URL}: {exc}")
            else:
                if response.ok:
                    st.session_state.backend_token = response.json()["access_token"]
                    st.rerun()
                else:
                    show_api_error(response)

    with create_account_tab:
        st.subheader("Create your account")
        st.info(
            "1. Enter your email address and select **Create account**.\n\n"
            "2. Open the verification link sent to your inbox.\n\n"
            "3. Choose your password on the verification page to activate your account.",
            title="How sign-up works",
        )
        with st.form("register_form"):
            signup_email = st.text_input("Email address", key="signup_email", autocomplete="email")
            register_clicked = st.form_submit_button("Create account", type="primary")
        if register_clicked:
            try:
                register_response = backend_request(
                    "POST",
                    "/auth/register",
                    json={"email": signup_email},
                )
            except requests.RequestException as exc:
                st.error(f"Could not connect to the backend at {BACKEND_URL}: {exc}")
            else:
                if register_response.status_code == 202:
                    st.success(
                        "If this email can be registered, a verification link has been sent. "
                        "Open it to choose a password and complete sign-up."
                    )
                else:
                    show_api_error(register_response)

        with st.expander("Already registered but need another verification email?"):
            with st.form("resend_verification_form"):
                resend_email = st.text_input("Email address", key="resend_email")
                resend_clicked = st.form_submit_button("Resend verification email")
            if resend_clicked:
                try:
                    resend_response = backend_request(
                        "POST",
                        "/auth/resend-verification",
                        json={"email": resend_email},
                    )
                except requests.RequestException as exc:
                    st.error(f"Could not connect to the backend at {BACKEND_URL}: {exc}")
                else:
                    if resend_response.status_code == 202:
                        st.success(
                            "If this address needs verification, an email has been sent."
                        )
                    else:
                        show_api_error(resend_response)
    st.stop()

token = st.session_state.backend_token
try:
    profile_response = backend_request("GET", "/auth/me", token=token)
except requests.RequestException as exc:
    st.error(f"Could not connect to the backend at {BACKEND_URL}: {exc}")
    st.stop()
if profile_response.status_code == 401:
    st.session_state.backend_token = ""
    st.warning("Your login expired. Please sign in again.")
    st.stop()
if not profile_response.ok:
    show_api_error(profile_response)
    st.stop()

try:
    contacts_response = backend_request("GET", "/contacts", token=token)
except requests.RequestException as exc:
    st.error(f"Could not load backend data: {exc}")
    st.stop()
if not contacts_response.ok:
    show_api_error(contacts_response)
    st.stop()
saved_contacts: list[dict[str, Any]] = contacts_response.json()
with st.container(horizontal=True):
    st.metric("Saved contacts", f"{len(saved_contacts):,}", border=True)

chat_tab, audience_tab = st.tabs(["Chat", "Audience"])

with audience_tab:
    st.subheader("Manage audience")
    contact_source = st.segmented_control(
        "Import contacts from",
        ["File upload", "Device contacts"],
        default="File upload",
        key="contact_source",
    )

    if contact_source == "File upload":
        st.markdown(
            "Upload a CSV, Excel (`.xlsx`, `.xls`), or Word (`.docx`) file. "
            "Files need a `phone` column; Excel uses the first worksheet. "
            "Word documents need a contact table with column headers in the first row, including `phone`. "
            "For numbers without a country prefix, add a `country_code` column using ISO 2-letter codes "
            "(for example, `GH` or `GB`). Numbers already starting with `+` or `00` are used as international numbers. "
            "Phone values may include `+`, `00`, spaces, "
            "or common separators. Keep phone numbers as text in spreadsheets to avoid rounding or scientific notation. "
            "Add `whatsapp_opted_in` and/or `sms_opted_in` "
            "as `true` only when that contact has consented to that channel. Optional "
            "`name` / `first_name` and other columns are saved as contact details."
        )
        sample = pd.DataFrame(
            {
                "phone": ["+14155550123", "+442079460123"],
                "whatsapp_opted_in": ["true", "false"],
                "sms_opted_in": ["false", "true"],
                "name": ["Alex", "Sam"],
                "order_id": ["A-104", "B-209"],
            }
        )
        st.download_button(
            "Download CSV example",
            sample.to_csv(index=False),
            file_name="messaging_contacts_example.csv",
            mime="text/csv",
            icon=":material/download:",
        )
        uploaded_file = st.file_uploader(
            "Upload contacts file",
            type=["csv", "xlsx", "xls", "docx"],
        )
        if uploaded_file is not None:
            try:
                frame = read_contact_file(uploaded_file)
            except (
                BadZipFile,
                InvalidFileException,
                ImportError,
                OSError,
                PackageNotFoundError,
                UnicodeDecodeError,
                ValueError,
                XLRDError,
                pd.errors.ParserError,
            ) as exc:
                st.error(f"Could not read this contacts file: {exc}")
            else:
                valid, excluded, error = parse_contact_upload(frame)
                if error:
                    st.error(error)
                else:
                    st.session_state.contact_upload_preview = valid
                    if not excluded.empty:
                        st.warning(f"{len(excluded)} row(s) will be skipped.")
                        st.dataframe(
                            excluded,
                            hide_index=True,
                            alt="Invalid or duplicate contact rows excluded from import",
                        )

        pending_import = st.session_state.contact_upload_preview
        if pending_import:
            st.caption(
                f"{len(pending_import)} valid unique contact(s) ready. "
                "Contacts without opt-in are saved but cannot be messaged."
            )
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "name": contact["name"],
                            "phone": contact["phone"],
                            "whatsapp_opted_in": contact["opted_in"],
                            "sms_opted_in": contact["sms_opted_in"],
                        }
                        for contact in pending_import[:100]
                    ]
                ),
                hide_index=True,
                alt="Preview of contacts and messaging consent to import",
            )
            if st.button("Save contacts", type="primary", icon=":material/save:"):
                try:
                    imported_response = backend_request(
                        "POST",
                        "/contacts/import",
                        token=token,
                        json={"contacts": pending_import},
                    )
                except requests.RequestException as exc:
                    st.error(f"Could not save contacts: {exc}")
                else:
                    if imported_response.ok:
                        st.session_state.contact_upload_preview = None
                        st.success(
                            f"Saved {imported_response.json()['imported']} new contact(s); "
                            f"updated {imported_response.json()['updated']} existing contact(s)."
                        )
                        st.rerun()
                    else:
                        show_api_error(imported_response)
    else:
        st.info(
            "Only contacts you choose are shared with the app. WhatsApp and SMS consent "
            "start unchecked; choosing a contact is not consent. After choosing contacts, "
            "review them below and click Save selected contacts.",
            title="Review privacy and consent",
        )
        device_regions = sorted(
            region
            for region in phonenumbers.SUPPORTED_REGIONS
            if phonenumbers.country_code_for_region(region)
        )
        device_region_options = ["Choose country for local numbers", *device_regions]
        device_region = st.selectbox(
            "Country for local-format phone numbers",
            device_region_options,
            format_func=lambda region: (
                region
                if region == "Choose country for local numbers"
                else f"{region} (+{phonenumbers.country_code_for_region(region)})"
            ),
            help="Applies only to numbers without + or 00. International numbers are kept unchanged.",
            key="device_contacts_country_region",
        )
        device_region = None if device_region == "Choose country for local numbers" else device_region
        picker_result = device_contacts_picker(key="device_contacts_picker")
        if picker_result.picker_error:
            st.error(f"Could not open the device contacts picker: {picker_result.picker_error}")
        if picker_result.picked is not None:
            candidates: list[dict[str, Any]] = []
            for entry in picker_result.picked:
                if isinstance(entry, dict):
                    raw_phone = str(entry.get("phone", "")).strip()
                    international = raw_phone.startswith("+") or raw_phone.startswith("00")
                    if not international and not device_region:
                        continue
                    phone = normalize_phone_number(
                        raw_phone,
                        region=None if international else device_region,
                    )
                    if PHONE_PATTERN.fullmatch(phone):
                        candidates.append(
                            {
                                "phone": phone,
                                "name": str(entry.get("name", "")).strip(),
                                "opted_in": False,
                                "sms_opted_in": False,
                                "custom_fields": {},
                            }
                        )
            st.session_state.device_contact_candidates = candidates
            st.session_state.device_contact_batch += 1

        candidates = st.session_state.device_contact_candidates
        if candidates is not None:
            candidate_frame = pd.DataFrame(
                [
                    {
                        "phone": candidate["phone"],
                        "name": candidate["name"],
                        "opted_in": False,
                        "sms_opted_in": False,
                    }
                    for candidate in candidates
                ]
            )
            if not candidate_frame.empty:
                st.caption("Review the selected contacts and consent settings, then click Save selected contacts.")
                edited_candidates = st.data_editor(
                    candidate_frame,
                    key=f"device_contact_editor_{st.session_state.device_contact_batch}",
                    num_rows="fixed",
                    disabled=["phone", "name"],
                    column_config={
                        "phone": st.column_config.TextColumn("Phone number"),
                        "name": st.column_config.TextColumn("Name"),
                        "opted_in": st.column_config.CheckboxColumn("WhatsApp consent"),
                        "sms_opted_in": st.column_config.CheckboxColumn("SMS consent"),
                    },
                    hide_index=True,
                    alt="Selected device contacts and their consent by messaging channel",
                )
                if st.button("Save selected contacts", type="primary", icon=":material/save:"):
                    payload_contacts = [
                        {
                            "phone": row["phone"],
                            "name": row["name"],
                            "opted_in": bool(row["opted_in"]),
                            "sms_opted_in": bool(row["sms_opted_in"]),
                            "custom_fields": {},
                        }
                        for _, row in edited_candidates.iterrows()
                    ]
                    try:
                        saved_response = backend_request(
                            "POST",
                            "/contacts/import",
                            token=token,
                            json={"contacts": payload_contacts},
                        )
                    except requests.RequestException as exc:
                        st.error(f"Could not save contacts: {exc}")
                    else:
                        if saved_response.ok:
                            st.session_state.device_contact_candidates = None
                            st.success(f"Saved {len(payload_contacts)} selected contact(s).")
                            st.rerun()
                        else:
                            show_api_error(saved_response)
            else:
                st.warning(
                    "No valid phone numbers were returned. For numbers beginning with 0, "
                    "choose their country above and select the contacts again. "
                    "International numbers should include + or 00."
                )

    if saved_contacts:
        st.divider()
        st.subheader("Saved contacts")
        editor_frame = pd.DataFrame(
            [
                {
                    "id": contact["id"],
                    "name": contact["name"],
                    "phone": contact["phone"],
                    "opted_in": contact["opted_in"],
                    "sms_opted_in": contact["sms_opted_in"],
                    "selected": False,
                }
                for contact in saved_contacts
            ]
        )
        edited_contacts = st.data_editor(
            editor_frame,
            key="saved_contacts_editor",
            disabled=["id", "name", "phone"],
            column_config={
                "id": None,
                "name": st.column_config.TextColumn("Name"),
                "phone": st.column_config.TextColumn("Phone"),
                "opted_in": st.column_config.CheckboxColumn("WhatsApp consent"),
                "sms_opted_in": st.column_config.CheckboxColumn("SMS consent"),
                "selected": st.column_config.CheckboxColumn("Select to message"),
            },
            hide_index=True,
            alt="Saved contacts, channel consent, and message selection",
        )
        if st.button("Save consent changes", icon=":material/save:"):
            saved_by_id = {contact["id"]: contact for contact in saved_contacts}
            update_errors = []
            for _, row in edited_contacts.iterrows():
                contact_id = int(row["id"])
                consent_updates = {}
                if bool(row["opted_in"]) != bool(saved_by_id[contact_id]["opted_in"]):
                    consent_updates["opted_in"] = bool(row["opted_in"])
                if bool(row["sms_opted_in"]) != bool(saved_by_id[contact_id]["sms_opted_in"]):
                    consent_updates["sms_opted_in"] = bool(row["sms_opted_in"])
                if consent_updates:
                    try:
                        update_response = backend_request(
                            "PATCH",
                            f"/contacts/{contact_id}",
                            token=token,
                            json=consent_updates,
                        )
                    except requests.RequestException as exc:
                        update_errors.append(str(exc))
                        break
                    if not update_response.ok:
                        update_errors.append(f"Contact update failed ({update_response.status_code}).")
                        break
            if update_errors:
                st.error(update_errors[0])
            else:
                st.success("Consent changes saved.")
                st.rerun()
    else:
        edited_contacts = pd.DataFrame(
            columns=["id", "name", "phone", "opted_in", "sms_opted_in", "selected"]
        )
        st.info("No contacts saved yet. Import a CSV or choose contacts from a supported device.")

with chat_tab:
    st.subheader("Chat")
    st.info(
        "This app prepares one message at a time and opens WhatsApp or your phone's SMS app. "
        "You can reuse the same message for multiple selected recipients, one recipient at a time. "
        "Review each draft there and tap **Send** yourself. The app does not send messages in the "
        "background or track delivery.",
        title="You confirm every message on your phone",
    )
    if not saved_contacts:
        st.info("Save contacts in Audience before preparing a message.")
    else:
        selected_rows = (
            edited_contacts.loc[edited_contacts["selected"].astype(bool)]
            if "selected" in edited_contacts
            else pd.DataFrame()
        )
        selected_ids = [int(value) for value in selected_rows["id"].tolist()]
        stored_contact_by_id = {contact["id"]: contact for contact in saved_contacts}
        if not selected_ids:
            st.info("Select one or more contacts in Audience to prepare a message.")

        channel = st.segmented_control(
            "Send with",
            ["WhatsApp", "SMS"],
            default="WhatsApp",
            key="phone_message_channel",
        )
        consent_field = "opted_in" if channel == "WhatsApp" else "sms_opted_in"
        not_consented = [
            contact_id
            for contact_id in selected_ids
            if not stored_contact_by_id[contact_id][consent_field]
        ]
        if not_consented:
            st.warning(
                f"{len(not_consented)} selected contact(s) do not have saved {channel} consent "
                "and will not be available as recipients."
            )
        eligible_ids = [
            contact_id
            for contact_id in selected_ids
            if stored_contact_by_id[contact_id][consent_field]
        ]
        if eligible_ids:
            recipient_key = f"phone_message_recipient_{channel}"
            if st.session_state.get(recipient_key) not in eligible_ids:
                st.session_state[recipient_key] = eligible_ids[0]
            selected_contact_id = st.selectbox(
                "Recipient",
                eligible_ids,
                format_func=lambda contact_id: (
                    f"{stored_contact_by_id[contact_id]['name'] or 'Contact'} "
                    f"({stored_contact_by_id[contact_id]['phone']})"
                ),
                key=recipient_key,
            )
            st.caption(
                f"Recipient {eligible_ids.index(selected_contact_id) + 1} of {len(eligible_ids)} "
                "selected contacts. The same message is prepared for each recipient individually."
            )
            message = st.text_area(
                "Message",
                key="phone_message_text",
                max_chars=4096,
                help="Use the same message for the selected recipients. Each phone-app draft opens individually.",
            )
            if message.strip():
                recipient_phone = stored_contact_by_id[selected_contact_id]["phone"]
                encoded_message = quote(message, safe="")
                if channel == "WhatsApp":
                    phone_digits = recipient_phone.lstrip("+")
                    message_url = f"https://wa.me/{phone_digits}?text={encoded_message}"
                    button_label = "Open WhatsApp"
                else:
                    message_url = f"sms:{recipient_phone}?body={encoded_message}"
                    button_label = "Open SMS"
                st.link_button(
                    button_label,
                    message_url,
                    type="primary",
                    icon=":material/open_in_new:",
                )
            else:
                st.caption("Enter a message to open it in your selected phone app.")
            if len(eligible_ids) > 1:
                st.button(
                    "Next recipient",
                    icon=":material/arrow_forward:",
                    on_click=advance_message_recipient,
                    args=(recipient_key, eligible_ids, selected_contact_id, 1),
                )

with st.sidebar.container(height="stretch", vertical_alignment="bottom"):
    st.success(f"Signed in as {profile_response.json()['email']}")
    if st.button("Sign out", icon=":material/logout:"):
        st.session_state.backend_token = ""
        st.rerun()
