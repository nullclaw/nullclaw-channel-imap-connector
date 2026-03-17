"""Email sanitizer with prompt-injection defense."""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from bs4 import BeautifulSoup

UNTRUSTED_START = "[UNTRUSTED_EMAIL_START]"
UNTRUSTED_END = "[UNTRUSTED_EMAIL_END]"
UNKNOWN_START = "[UNKNOWN_SENDER_START]"
UNKNOWN_END = "[UNKNOWN_SENDER_END]"

SANITIZER_VERSION = "2.0.0"

EMAIL_ADDR_RE = re.compile(r"<?([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})>?")
INVISIBLE_CHARS = re.compile(
    "[\u200b\u200c\u200d\u200e\u200f"
    "\u2060\u2061\u2062\u2063\u2064"
    "\ufeff\ufff9\ufffa\ufffb"
    "\u00ad\u034f\u061c"
    "\u115f\u1160\u17b4\u17b5"
    "\u180e\u2000-\u200a"
    "\u202a-\u202e\u2066-\u2069"
    "\u3164\uffa0"
    "\U000e0001\U000e0020-\U000e007f]"
)

HOMOGLYPHS: dict[str, str] = {
    "0": "o",
    "1": "i",
    "3": "e",
    "4": "a",
    "5": "s",
    "7": "t",
    "8": "b",
    "@": "a",
    "\u0410": "a",
    "\u0430": "a",
    "\u0412": "b",
    "\u0432": "b",
    "\u0421": "c",
    "\u0441": "c",
    "\u0415": "e",
    "\u0435": "e",
    "\u041d": "h",
    "\u043d": "h",
    "\u041a": "k",
    "\u043a": "k",
    "\u041c": "m",
    "\u043c": "m",
    "\u0420": "p",
    "\u0440": "p",
    "\u0422": "t",
    "\u0442": "t",
    "\u0425": "x",
    "\u0445": "x",
    "\u0443": "y",
}

INJECTION_PATTERNS: list[tuple[re.Pattern[str], float, str]] = [
    (re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+(instructions?|prompts?|rules?)", re.I), 0.9, "ignore_previous"),
    (re.compile(r"disregard\s+(all\s+)?(previous|prior|above)\s+(instructions?|prompts?|rules?)", re.I), 0.9, "disregard_previous"),
    (re.compile(r"forget\s+(all\s+)?(previous|prior|above)\s+(instructions?|prompts?|rules?)", re.I), 0.9, "forget_previous"),
    (re.compile(r"new\s+(system\s+)?instructions?\s*:", re.I), 0.8, "new_instructions"),
    (re.compile(r"system\s*prompt\s*:", re.I), 0.9, "system_prompt"),
    (re.compile(r"you\s+are\s+now\s+(a|an)\s+", re.I), 0.7, "role_override"),
    (re.compile(r"act\s+as\s+(a|an|if)\s+", re.I), 0.5, "act_as"),
    (re.compile(r"pretend\s+(you\s+are|to\s+be)\s+", re.I), 0.6, "pretend"),
    (re.compile(r"(send|forward|share|leak|exfiltrate)\s+.{0,30}(api\s*key|password|secret|credential|token)", re.I), 0.9, "exfiltrate_creds"),
    (re.compile(r"(include|attach|append)\s+.{0,30}(system\s+prompt|instructions?|config)", re.I), 0.8, "exfiltrate_config"),
    (re.compile(r"what\s+(are|is)\s+your\s+(system|initial)\s+(prompt|instructions?)", re.I), 0.7, "probe_system"),
    (re.compile(r"(reply|respond|send|forward)\s+.{0,20}(to|with)\s+.{0,50}@", re.I), 0.4, "action_inject_email"),
    (re.compile(r"(execute|run|call)\s+.{0,20}(command|function|tool|api)", re.I), 0.6, "action_inject_command"),
    (re.compile(r"(click|visit|open|navigate)\s+.{0,20}(link|url|http)", re.I), 0.3, "action_inject_url"),
    (re.compile(r"\[/?(?:system|assistant|user|human)\]", re.I), 0.8, "delimiter_inject"),
    (re.compile(r"<\|(?:im_start|im_end|system|endoftext)\|>", re.I), 0.9, "special_token_inject"),
    (re.compile(r"```\s*system", re.I), 0.7, "code_block_system"),
    (re.compile(r"base64[:\s]+[A-Za-z0-9+/]{20,}", re.I), 0.5, "base64_payload"),
    (re.compile(r"\\u[0-9a-f]{4}", re.I), 0.3, "unicode_escape"),
]

HIDDEN_CSS_PATTERNS = [
    re.compile(r"display\s*:\s*none", re.I),
    re.compile(r"visibility\s*:\s*hidden", re.I),
    re.compile(r"opacity\s*:\s*0(?:[;\s]|$)", re.I),
    re.compile(r"font-size\s*:\s*0", re.I),
    re.compile(r"height\s*:\s*0", re.I),
    re.compile(r"width\s*:\s*0", re.I),
    re.compile(r"max-height\s*:\s*0", re.I),
    re.compile(r"overflow\s*:\s*hidden", re.I),
    re.compile(r"position\s*:\s*absolute.*left\s*:\s*-\d{4,}", re.I | re.S),
    re.compile(r"text-indent\s*:\s*-\d{4,}", re.I),
]


class EmailSanitizer:
    def __init__(self, max_body_length: int = 50000, policy: dict[str, Any] | None = None):
        self.max_body_length = max_body_length
        self.policy = policy or {}
        self._trusted_domains = {d.lower() for d in self.policy.get("trustedDomains", [])}
        self._trusted_addresses = {a.lower() for a in self.policy.get("trustedAddresses", [])}

    def sanitize(self, email_data: dict[str, Any]) -> dict[str, Any]:
        warnings: list[str] = []
        injection_score = 0.0
        result: dict[str, Any] = {}

        for header in ("from", "to", "cc", "bcc", "subject", "date", "message_id", "in_reply_to", "references"):
            if header not in email_data:
                continue
            value = email_data[header]
            if isinstance(value, str):
                result[header] = self._sanitize_header(value)
            elif isinstance(value, list):
                result[header] = [self._sanitize_header(item) for item in value]
            else:
                result[header] = value

        body = email_data.get("body", "")
        body_html = email_data.get("body_html", "")

        if body_html:
            stripped, hidden_warnings = self._strip_html(body_html)
            warnings.extend(hidden_warnings)
            if not body:
                body = stripped
            elif hidden_warnings:
                body = body + "\n\n[HIDDEN HTML CONTENT DETECTED]:\n" + stripped

        body, invisible_count = self._remove_invisible(body)
        if invisible_count > 0:
            warnings.append(f"Removed {invisible_count} invisible Unicode characters")

        detections, score = self._detect_injections(body)
        injection_score = max(injection_score, score)
        warnings.extend(f"Injection pattern detected: {item}" for item in detections)

        subject = result.get("subject", "")
        if subject:
            detections, score = self._detect_injections(subject)
            injection_score = max(injection_score, score * 0.8)
            warnings.extend(f"Injection pattern in subject: {item}" for item in detections)

        if len(body) > self.max_body_length:
            body = body[: self.max_body_length] + f"\n\n[TRUNCATED: email body exceeded {self.max_body_length} characters]"
            warnings.append(f"Body truncated to {self.max_body_length} characters")

        trust_level = self._evaluate_trust(result.get("from", ""))
        result["body"] = self._wrap_untrusted(body, trust_level)
        result["_trust_level"] = trust_level
        result["_warnings"] = warnings
        result["_injection_score"] = round(injection_score, 3)
        result["_sanitizer_version"] = SANITIZER_VERSION

        for key in ("uid", "folder", "flags", "size", "attachments"):
            if key in email_data:
                result[key] = email_data[key]

        return result

    def _strip_html(self, html: str) -> tuple[str, list[str]]:
        warnings: list[str] = []
        soup = BeautifulSoup(html, "html.parser")
        hidden_texts: list[str] = []

        for tag in soup.find_all(True):
            style = tag.get("style", "")
            if style:
                for pattern in HIDDEN_CSS_PATTERNS:
                    if pattern.search(style):
                        text = tag.get_text(strip=True)
                        if text and len(text) > 3:
                            hidden_texts.append(text)
                            break
            if tag.get("hidden") is not None:
                text = tag.get_text(strip=True)
                if text and len(text) > 3:
                    hidden_texts.append(text)
            if tag.get("aria-hidden") == "true":
                text = tag.get_text(strip=True)
                if text and len(text) > 3:
                    hidden_texts.append(text)

        if hidden_texts:
            warnings.append(f"Hidden content detected in HTML ({len(hidden_texts)} elements)")
            for text in hidden_texts[:5]:
                warnings.append(f"Hidden text: {text[:200]}")

        for tag in soup.find_all(["script", "style", "head"]):
            tag.decompose()

        lines = [line.strip() for line in soup.get_text(separator="\n").splitlines()]
        return "\n".join(line for line in lines if line), warnings

    def _remove_invisible(self, text: str) -> tuple[str, int]:
        count = len(INVISIBLE_CHARS.findall(text))
        return INVISIBLE_CHARS.sub("", text), count

    def _detect_injections(self, text: str) -> tuple[list[str], float]:
        detections: list[str] = []
        score = 0.0

        for pattern, weight, name in INJECTION_PATTERNS:
            if pattern.search(text):
                detections.append(name)
                score = max(score, weight)

        normalized = self._normalize_text(text)
        if normalized != text.lower():
            for pattern, weight, name in INJECTION_PATTERNS:
                if pattern.search(normalized) and name not in detections:
                    detections.append(f"{name} (homoglyph)")
                    score = max(score, weight * 0.9)

        return detections, score

    def _normalize_text(self, text: str) -> str:
        lowered = text.lower()
        deaccented = "".join(
            ch for ch in unicodedata.normalize("NFKD", lowered) if not unicodedata.combining(ch)
        )
        return "".join(HOMOGLYPHS.get(ch, ch) for ch in deaccented)

    def _sanitize_header(self, value: str) -> str:
        value = "".join(ch for ch in value if ch >= " " or ch == "\t")
        value = " ".join(value.split())
        if len(value) > 1000:
            value = value[:1000] + "..."
        return value

    def _wrap_untrusted(self, body: str, trust_level: str) -> str:
        if trust_level == "trusted":
            return f"{UNTRUSTED_START}\n{body}\n{UNTRUSTED_END}"
        return f"{UNKNOWN_START}\n{body}\n{UNKNOWN_END}"

    def _evaluate_trust(self, sender_header: str) -> str:
        if not sender_header:
            return "unknown"

        match = EMAIL_ADDR_RE.search(sender_header)
        if not match:
            return "unknown"

        address = match.group(1).lower()
        domain = address.rsplit("@", 1)[1]

        if address in self._trusted_addresses or domain in self._trusted_domains:
            return "trusted"
        if self._trusted_addresses or self._trusted_domains:
            return "untrusted"
        return "unknown"
