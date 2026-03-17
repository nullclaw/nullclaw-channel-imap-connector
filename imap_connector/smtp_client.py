"""SMTP client for sending emails."""

from __future__ import annotations

import os
import re
import smtplib
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid
from html import escape as html_escape
from typing import Any


def _is_table_separator(line: str) -> bool:
    stripped = line.strip().strip("|").strip()
    return bool(stripped) and all(ch in "-: " for ch in stripped.replace("|", ""))


def _render_inline(text: str) -> str:
    text = re.sub(
        r"`([^`]+)`",
        r'<code style="background:#f4f4f4;padding:2px 6px;border-radius:3px;font-family:monospace;font-size:0.9em;">\1</code>',
        text,
    )
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"~~(.+?)~~", r"<s>\1</s>", text)
    text = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2" style="color:#0066cc;">\1</a>', text)
    text = re.sub(r"(?<![_\w])_([^_]+?)_(?![_\w])", r"<em>\1</em>", text)
    return text


def markdown_to_email_html(text: str) -> str:
    lines = text.split("\n")
    result: list[str] = []
    in_list = False
    index = 0

    while index < len(lines):
        line = lines[index]

        if line.startswith("```"):
            code_lines: list[str] = []
            index += 1
            while index < len(lines) and not lines[index].startswith("```"):
                code_lines.append(lines[index])
                index += 1
            if index < len(lines):
                index += 1
            code_content = html_escape("\n".join(code_lines))
            result.append(
                '<pre style="background:#f4f4f4;padding:12px;border-radius:6px;'
                'font-family:monospace;font-size:0.9em;overflow-x:auto;">'
                f"{code_content}</pre>"
            )
            continue

        if in_list and not re.match(r"^[-*] ", line):
            result.append("</ul>")
            in_list = False

        if line.strip() == "":
            result.append("<p>")
            index += 1
            continue

        header_match = re.match(r"^(#{1,6}) (.+)$", line)
        if header_match:
            level = min(len(header_match.group(1)) + 1, 6)
            result.append(
                f'<h{level} style="margin:0.5em 0;color:#1a1a1a;">'
                f"{_render_inline(html_escape(header_match.group(2)))}</h{level}>"
            )
            index += 1
            continue

        bullet_match = re.match(r"^[-*] (.+)$", line)
        if bullet_match:
            if not in_list:
                result.append('<ul style="margin:0.5em 0;padding-left:1.5em;">')
                in_list = True
            result.append(f'<li style="margin:2px 0;">{_render_inline(html_escape(bullet_match.group(1)))}</li>')
            index += 1
            continue

        if line.startswith("|"):
            table_lines: list[str] = []
            while index < len(lines) and lines[index].startswith("|"):
                table_lines.append(lines[index])
                index += 1
            if len(table_lines) >= 2:
                result.append('<table style="border-collapse:collapse;margin:0.5em 0;width:100%;">')
                row_index = 0
                for table_line in table_lines:
                    if _is_table_separator(table_line):
                        row_index += 1
                        continue
                    cells = [cell.strip() for cell in table_line.strip("|").split("|")]
                    result.append("<tr>")
                    for cell in cells:
                        rendered = _render_inline(html_escape(cell))
                        if row_index == 0:
                            result.append(
                                '<th style="border:1px solid #ddd;padding:8px 12px;'
                                'background:#f8f8f8;text-align:left;font-weight:600;">'
                                f"{rendered}</th>"
                            )
                        else:
                            result.append(f'<td style="border:1px solid #ddd;padding:8px 12px;">{rendered}</td>')
                    result.append("</tr>")
                    row_index += 1
                result.append("</table>")
                continue

        result.append(_render_inline(html_escape(line)) + "<br>")
        index += 1

    if in_list:
        result.append("</ul>")

    return "\n".join(result)


class SmtpClient:
    def __init__(self, host: str, username: str, password: str, *, port: int = 587, tls: bool = True):
        self.host = host
        self.username = username
        self.password = password
        self.port = port
        self.tls = tls

    def send_email(
        self,
        *,
        from_addr: str,
        to: list[str],
        subject: str,
        body: str,
        cc: list[str] | None = None,
        in_reply_to: str | None = None,
        references: str | None = None,
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        has_attachments = bool(attachments)
        html_body = markdown_to_email_html(body)

        if has_attachments:
            message = MIMEMultipart("mixed")
            body_part = MIMEMultipart("alternative")
            body_part.attach(MIMEText(body, "plain", "utf-8"))
            body_part.attach(MIMEText(html_body, "html", "utf-8"))
            message.attach(body_part)
        else:
            message = MIMEMultipart("alternative")
            message.attach(MIMEText(body, "plain", "utf-8"))
            message.attach(MIMEText(html_body, "html", "utf-8"))

        message["From"] = from_addr
        message["To"] = ", ".join(to)
        message["Subject"] = subject
        message["Date"] = formatdate(localtime=True)
        message["Message-ID"] = make_msgid()

        if cc:
            message["Cc"] = ", ".join(cc)
        if in_reply_to:
            message["In-Reply-To"] = in_reply_to
        if references:
            message["References"] = references

        for path in attachments or []:
            filename = os.path.basename(path)
            with open(path, "rb") as handle:
                part = MIMEApplication(handle.read(), Name=filename)
            part["Content-Disposition"] = f'attachment; filename="{filename}"'
            message.attach(part)

        all_recipients = list(to)
        if cc:
            all_recipients.extend(cc)

        with smtplib.SMTP(self.host, self.port) as server:
            if self.tls:
                server.starttls()
            server.login(self.username, self.password)
            server.sendmail(from_addr, all_recipients, message.as_string())

        return {
            "message_id": message["Message-ID"],
            "to": to,
            "cc": cc or [],
            "subject": subject,
            "attachments": [os.path.basename(item) for item in attachments or []],
        }

    @staticmethod
    def validate_recipients(recipients: list[str], allowed_domains: list[str]) -> tuple[bool, list[str]]:
        if not allowed_domains:
            return True, []

        violations: list[str] = []
        allowed = {domain.lower() for domain in allowed_domains}
        for address in recipients:
            if "@" not in address:
                continue
            domain = address.rsplit("@", 1)[1].lower().strip(">").strip()
            if domain not in allowed:
                violations.append(f"{address} (domain {domain} not in allowed list)")
        return len(violations) == 0, violations
