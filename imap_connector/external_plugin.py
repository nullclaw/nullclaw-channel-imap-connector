"""Long-lived ExternalChannel plugin for bidirectional email."""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from email import message_from_bytes
from email.utils import getaddresses, parseaddr
from pathlib import Path
from typing import Any

from .imap_client import ImapClient
from .sanitizer import EmailSanitizer
from .smtp_client import SmtpClient

MAX_SEEN_UIDS = 512


class JsonRpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class ReplyContext:
    recipient: str
    subject: str
    in_reply_to: str
    references: str


class ImapConnectorPlugin:
    def __init__(self) -> None:
        self.write_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.runtime_name = "imap_connector"
        self.account_id = "default"
        self.state_dir: str | None = None
        self.running = False

        self.imap_config: dict[str, Any] = {}
        self.smtp_config: dict[str, Any] = {}
        self.policy: dict[str, Any] = {}
        self.from_address = ""
        self.poll_interval_secs = 60
        self.max_body_length = 50000
        self.attachment_save_dir: str | None = None
        self.attachment_extensions: list[str] = [".pdf", ".docx"]
        self.attachment_max_bytes = 20 * 1024 * 1024
        self.state_file = "imap-connector-state.json"

        self.poll_thread: threading.Thread | None = None
        self.stop_event: threading.Event | None = None
        self.last_poll_at = 0.0
        self.last_poll_ok = False
        self.last_error = ""
        self.seen_uids: deque[str] = deque(maxlen=MAX_SEEN_UIDS)
        self.seen_uid_index: set[str] = set()

    def run(self) -> None:
        try:
            for line in sys.stdin:
                line = line.strip()
                if not line:
                    continue
                self.handle_line(line)
        finally:
            self.stop()

    def handle_line(self, line: str) -> None:
        try:
            request = json.loads(line)
        except json.JSONDecodeError as exc:
            self.log(f"ignoring malformed JSON-RPC line: {exc}")
            return

        request_id = request.get("id")
        method = request.get("method")
        params = request.get("params")

        if not isinstance(method, str):
            if request_id is not None:
                self.respond_error(request_id, -32600, "invalid request")
            return

        if params is None:
            params = {}
        if not isinstance(params, dict):
            if request_id is not None:
                self.respond_error(request_id, -32602, "params must be an object")
            return

        try:
            result = self.dispatch(method, params)
        except JsonRpcError as exc:
            if request_id is not None:
                self.respond_error(request_id, exc.code, exc.message)
            return
        except Exception as exc:
            self.log(f"request failed for method={method}: {exc}")
            if request_id is not None:
                self.respond_error(request_id, -32000, str(exc))
            return

        if request_id is not None:
            self.respond_result(request_id, result)

    def dispatch(self, method: str, params: dict[str, Any]) -> Any:
        if method == "get_manifest":
            return {
                "protocol_version": 2,
                "capabilities": {
                    "health": True,
                    "streaming": False,
                    "send_rich": False,
                    "typing": False,
                },
            }
        if method == "start":
            return self.start(params)
        if method == "stop":
            return {"stopped": self.stop()}
        if method == "health":
            return self.health()
        if method == "send":
            return self.send(params)
        raise JsonRpcError(-32601, f"unknown method: {method}")

    def start(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = params.get("runtime")
        config = params.get("config", {})
        if not isinstance(runtime, dict):
            raise JsonRpcError(-32602, "runtime must be an object")
        if not isinstance(config, dict):
            raise JsonRpcError(-32602, "config must be an object")

        runtime_name = str(runtime.get("name") or "").strip()
        if not runtime_name:
            raise JsonRpcError(-32602, "runtime.name is required")

        self.runtime_name = runtime_name
        self.account_id = str(runtime.get("account_id") or "default").strip() or "default"
        self.state_dir = str(runtime.get("state_dir") or "").strip() or None

        self.imap_config = self._required_object(config, "imap")
        self.smtp_config = self._required_object(config, "smtp")
        self.from_address = str(config.get("from_address") or self.smtp_config.get("username") or "").strip()
        self.poll_interval_secs = self._positive_int(config.get("poll_interval_secs"), 60)
        self.max_body_length = self._positive_int(config.get("max_body_length"), 50000)
        self.attachment_save_dir = self._normalize_optional_path(config.get("attachment_save_dir"))
        self.attachment_extensions = self._normalize_extensions(config.get("attachment_extensions"))
        self.attachment_max_bytes = self._positive_int(config.get("attachment_max_bytes"), 20 * 1024 * 1024)
        self.state_file = str(config.get("state_file") or "imap-connector-state.json").strip() or "imap-connector-state.json"
        self.policy = self._build_policy(config)

        self.stop()
        self.running = True
        self.stop_event = threading.Event()
        with self.state_lock:
            self.seen_uids.clear()
            self.seen_uid_index.clear()
        self.load_state()

        self.poll_thread = threading.Thread(
            target=self.poll_loop,
            args=(self.stop_event,),
            name="imap-connector-poll",
            daemon=True,
        )
        self.poll_thread.start()
        return {"started": True}

    def stop(self) -> bool:
        self.running = False
        if self.stop_event is not None:
            self.stop_event.set()
        if self.poll_thread is not None:
            self.poll_thread.join(timeout=max(self.poll_interval_secs, 5))
            if self.poll_thread.is_alive():
                self.log("poll thread did not stop within timeout")
                return False
            self.poll_thread = None
        self.stop_event = None
        return True

    def health(self) -> dict[str, Any]:
        thread_alive = self.poll_thread is not None and self.poll_thread.is_alive()
        grace = max(float(self.poll_interval_secs * 2), 120.0)
        fresh = (time.time() - self.last_poll_at) < grace if self.last_poll_at else True
        healthy = self.running and thread_alive and (self.last_poll_ok or fresh)
        return {
            "healthy": healthy,
            "running": self.running,
            "thread_alive": thread_alive,
            "last_error": self.last_error,
        }

    def send(self, params: dict[str, Any]) -> dict[str, Any]:
        runtime = params.get("runtime")
        message = params.get("message")
        if not isinstance(runtime, dict):
            raise JsonRpcError(-32602, "runtime must be an object")
        if not isinstance(message, dict):
            raise JsonRpcError(-32602, "message must be an object")
        if str(runtime.get("name") or "").strip() != self.runtime_name:
            raise JsonRpcError(-32602, "runtime.name mismatch")
        if str(runtime.get("account_id") or "").strip() != self.account_id:
            raise JsonRpcError(-32602, "runtime.account_id mismatch")

        target = str(message.get("target") or "").strip()
        if not target:
            raise JsonRpcError(-32602, "message.target is required")

        stage = str(message.get("stage") or "final")
        if stage != "final":
            return {"accepted": True, "ignored_stage": stage}

        text = str(message.get("text") or "")
        if text.lstrip().startswith("[NO_REPLY]"):
            return {"accepted": True, "suppressed": True}

        subject, body = extract_subject_and_body(text)
        smtp = self.build_smtp_client()
        reply_context = decode_reply_target(target)

        if reply_context is not None:
            reply_subject = reply_context.subject
            if subject:
                reply_subject = subject
            result = smtp.send_email(
                from_addr=self.from_address or self.smtp_config["username"],
                to=[reply_context.recipient],
                subject=reply_subject,
                body=body,
                in_reply_to=reply_context.in_reply_to or None,
                references=reply_context.references or None,
            )
            return {"accepted": True, "message_id": result["message_id"]}

        recipient = normalize_target_recipient(target)
        if not recipient:
            raise JsonRpcError(-32602, "invalid recipient target")

        send_subject = subject or "nullclaw Message"
        result = smtp.send_email(
            from_addr=self.from_address or self.smtp_config["username"],
            to=[recipient],
            subject=send_subject,
            body=body,
        )
        return {"accepted": True, "message_id": result["message_id"]}

    def poll_loop(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            try:
                self.poll_once()
                self.last_poll_ok = True
                self.last_error = ""
            except Exception as exc:
                self.last_poll_ok = False
                self.last_error = str(exc)
                self.log(f"poll error: {exc}")
            finally:
                self.last_poll_at = time.time()

            stop_event.wait(self.poll_interval_secs)

    def poll_once(self) -> None:
        with ImapClient(
            host=str(self.imap_config["host"]),
            username=str(self.imap_config["username"]),
            password=str(self.imap_config["password"]),
            port=self._positive_int(self.imap_config.get("port"), 993),
            tls=bool(self.imap_config.get("tls", True)),
            max_body_length=self.max_body_length,
            policy=self.policy,
        ) as client:
            folder = str(self.imap_config.get("folder") or "INBOX")
            for uid in client.search_unseen_uids(folder):
                if self.has_seen_uid(uid):
                    continue
                raw_email = client.fetch_raw_email(uid, folder=folder)
                payload = self.build_inbound_payload(uid, raw_email)
                self.notify("inbound_message", payload)
                self.record_seen_uid(uid)
                client.mark_read(uid, folder=folder, read=True)

        self.save_state()

    def build_inbound_payload(self, uid: str, raw_email: bytes) -> dict[str, Any]:
        message = message_from_bytes(raw_email)
        sender_name, sender_addr = parseaddr(message.get("From", ""))
        sender_addr = sender_addr.strip().lower()
        if not sender_addr:
            raise RuntimeError("Email missing sender address")

        body, body_html, attachment_metadata = self._extract_body(message)
        sanitizer = EmailSanitizer(max_body_length=self.max_body_length, policy=self.policy)
        sanitized = sanitizer.sanitize(
            {
                "uid": uid,
                "from": message.get("From", ""),
                "subject": message.get("Subject", ""),
                "message_id": message.get("Message-ID", ""),
                "references": message.get("References", ""),
                "in_reply_to": message.get("In-Reply-To", ""),
                "body": body,
                "body_html": body_html,
                "attachments": attachment_metadata,
            }
        )

        saved_attachments = self.save_allowed_attachments(uid, message)
        attachment_lines = [
            f"- {item['filename']} (saved to: {item['path']})"
            for item in saved_attachments
        ]
        warning_lines = [f"- {item}" for item in sanitized.get("_warnings", [])]
        header_lines = [
            f"UID: {uid}",
            f"From: {sender_addr}",
            f"Subject: {sanitized.get('subject', '')}",
            f"Trust: {sanitized.get('_trust_level', 'unknown')}",
            f"Injection score: {sanitized.get('_injection_score', 0.0)}",
        ]
        if sender_name:
            header_lines.insert(1, f"Sender name: {sender_name}")
        if warning_lines:
            header_lines.append("Warnings:")
            header_lines.extend(warning_lines)
        if attachment_lines:
            header_lines.append("[ATTACHMENTS]")
            header_lines.extend(attachment_lines)
            header_lines.append("[/ATTACHMENTS]")

        references = sanitized.get("references", "")
        in_reply_to = sanitized.get("message_id", "")
        if references and in_reply_to and in_reply_to not in references:
            references = f"{references} {in_reply_to}".strip()
        elif not references:
            references = in_reply_to

        session_key = f"{self.runtime_name}:{self.account_id}:{sender_addr}"
        chat_id = encode_reply_target(
            ReplyContext(
                recipient=sender_addr,
                subject=reply_subject_for(sanitized.get("subject", "")),
                in_reply_to=in_reply_to,
                references=references,
            )
        )
        content = "\n".join(header_lines) + "\n\n" + sanitized["body"]

        metadata: dict[str, Any] = {
            "peer_kind": "direct",
            "peer_id": sender_addr,
            "message_id": uid,
        }
        if sender_name:
            metadata["sender_display_name"] = sender_name

        media = [item["path"] for item in saved_attachments]
        return {
            "message": {
                "sender_id": sender_addr,
                "chat_id": chat_id,
                "text": content,
                "session_key": session_key,
                "metadata": metadata,
                "media": media,
            }
        }

    def save_allowed_attachments(self, uid: str, message: Any) -> list[dict[str, str]]:
        if not self.attachment_save_dir:
            return []

        save_dir = Path(self.attachment_save_dir)
        save_dir.mkdir(parents=True, exist_ok=True)
        saved: list[dict[str, str]] = []
        for part in message.walk():
            content_disposition = str(part.get("Content-Disposition", ""))
            if "attachment" not in content_disposition:
                continue
            filename = part.get_filename() or "attachment.bin"
            lower_name = filename.lower()
            if self.attachment_extensions and not any(lower_name.endswith(ext) for ext in self.attachment_extensions):
                continue
            payload = part.get_payload(decode=True) or b""
            if len(payload) > self.attachment_max_bytes:
                continue
            target = save_dir / f"{uid}-{filename}"
            target.write_bytes(payload)
            saved.append({"filename": filename, "path": str(target)})
        return saved

    def build_smtp_client(self) -> SmtpClient:
        return SmtpClient(
            host=str(self.smtp_config["host"]),
            username=str(self.smtp_config["username"]),
            password=str(self.smtp_config["password"]),
            port=self._positive_int(self.smtp_config.get("port"), 587),
            tls=bool(self.smtp_config.get("tls", True)),
        )

    def load_state(self) -> None:
        path = self.state_path()
        if path is None or not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:
            self.log(f"failed to load state: {exc}")
            return

        with self.state_lock:
            self.seen_uids.clear()
            self.seen_uid_index.clear()
            for uid in data.get("seen_uids", [])[-MAX_SEEN_UIDS:]:
                self.seen_uids.append(uid)
                self.seen_uid_index.add(uid)

    def save_state(self) -> None:
        path = self.state_path()
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path.with_suffix(path.suffix + ".tmp")
        with self.state_lock:
            payload = {"seen_uids": list(self.seen_uids)}
        tmp_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp_path.replace(path)

    def state_path(self) -> Path | None:
        if not self.state_dir:
            return None
        return Path(self.state_dir) / self.state_file

    def has_seen_uid(self, uid: str) -> bool:
        with self.state_lock:
            return uid in self.seen_uid_index

    def record_seen_uid(self, uid: str) -> None:
        with self.state_lock:
            if uid in self.seen_uid_index:
                return
            if len(self.seen_uids) >= MAX_SEEN_UIDS:
                oldest = self.seen_uids.popleft()
                self.seen_uid_index.discard(oldest)
            self.seen_uids.append(uid)
            self.seen_uid_index.add(uid)

    def notify(self, method: str, params: dict[str, Any]) -> None:
        self.write_line({"jsonrpc": "2.0", "method": method, "params": params})

    def respond_result(self, request_id: Any, result: Any) -> None:
        self.write_line({"jsonrpc": "2.0", "id": request_id, "result": result})

    def respond_error(self, request_id: Any, code: int, message: str) -> None:
        self.write_line({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})

    def write_line(self, payload: dict[str, Any]) -> None:
        with self.write_lock:
            sys.stdout.write(json.dumps(payload, separators=(",", ":"), ensure_ascii=True))
            sys.stdout.write("\n")
            sys.stdout.flush()

    def log(self, message: str) -> None:
        print(f"[imap-connector] {message}", file=sys.stderr, flush=True)

    @staticmethod
    def _required_object(config: dict[str, Any], key: str) -> dict[str, Any]:
        value = config.get(key)
        if not isinstance(value, dict):
            raise JsonRpcError(-32602, f"config.{key} must be an object")
        for required in ("host", "username", "password"):
            if not str(value.get(required) or "").strip():
                raise JsonRpcError(-32602, f"config.{key}.{required} is required")
        return value

    @staticmethod
    def _positive_int(raw: Any, default: int) -> int:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return default
        return value if value > 0 else default

    def _normalize_optional_path(self, raw: Any) -> str | None:
        if not isinstance(raw, str) or not raw.strip():
            return None
        path = Path(raw.strip())
        if path.is_absolute():
            return str(path)
        return str(path.resolve())

    @staticmethod
    def _normalize_extensions(raw: Any) -> list[str]:
        if not isinstance(raw, list):
            return [".pdf", ".docx"]
        extensions = []
        for item in raw:
            if not isinstance(item, str):
                continue
            lowered = item.strip().lower()
            if not lowered:
                continue
            if not lowered.startswith("."):
                lowered = "." + lowered
            extensions.append(lowered)
        return extensions or [".pdf", ".docx"]

    def _build_policy(self, config: dict[str, Any]) -> dict[str, Any]:
        raw_policy = config.get("policy")
        if isinstance(raw_policy, dict):
            return raw_policy

        trusted_domains: list[str] = []
        trusted_addresses: list[str] = []
        for pattern in config.get("allow_from", []) or []:
            if not isinstance(pattern, str):
                continue
            token = pattern.strip()
            if not token:
                continue
            if token == "*":
                continue
            if token.startswith("*@"):
                trusted_domains.append(token[2:].lower())
            elif token.startswith("@"):
                trusted_domains.append(token[1:].lower())
            elif "@" in token:
                trusted_addresses.append(token.lower())
            else:
                trusted_domains.append(token.lower())
        return {"trustedDomains": trusted_domains, "trustedAddresses": trusted_addresses}

    @staticmethod
    def _extract_body(message: Any) -> tuple[str, str, list[dict[str, Any]]]:
        body = ""
        body_html = ""
        attachments: list[dict[str, Any]] = []

        if message.is_multipart():
            for part in message.walk():
                disposition = str(part.get("Content-Disposition", ""))
                content_type = part.get_content_type()
                if "attachment" in disposition:
                    payload = part.get_payload(decode=True) or b""
                    attachments.append(
                        {
                            "filename": part.get_filename() or "unnamed",
                            "content_type": content_type,
                            "size": len(payload),
                        }
                    )
                    continue
                payload = part.get_payload(decode=True)
                if not payload:
                    continue
                charset = part.get_content_charset() or "utf-8"
                decoded = payload.decode(charset, errors="replace")
                if content_type == "text/plain" and not body:
                    body = decoded
                elif content_type == "text/html" and not body_html:
                    body_html = decoded
        else:
            payload = message.get_payload(decode=True)
            if payload:
                charset = message.get_content_charset() or "utf-8"
                decoded = payload.decode(charset, errors="replace")
                if message.get_content_type() == "text/html":
                    body_html = decoded
                else:
                    body = decoded

        return body, body_html, attachments


def extract_subject_and_body(message: str) -> tuple[str | None, str]:
    if message.startswith("Subject: "):
        newline = message.find("\n")
        if newline != -1:
            return message[9:newline].strip(), message[newline + 1 :].lstrip()
    return None, message


def reply_subject_for(subject: str) -> str:
    stripped = subject.strip()
    if not stripped:
        return "Re: nullclaw Message"
    return stripped if stripped.lower().startswith("re:") else f"Re: {stripped}"


def normalize_target_recipient(target: str) -> str | None:
    if target.startswith("email:"):
        target = target[len("email:") :]
    if target.startswith("mailto:"):
        target = target[len("mailto:") :]
    recipients = [address for _, address in getaddresses([target]) if address]
    if len(recipients) != 1:
        return None
    return recipients[0].lower()


def encode_reply_target(context: ReplyContext) -> str:
    payload = {
        "recipient": context.recipient,
        "subject": context.subject,
        "in_reply_to": context.in_reply_to,
        "references": context.references,
    }
    encoded = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii")
    return f"reply:{encoded}"


def decode_reply_target(target: str) -> ReplyContext | None:
    if not target.startswith("reply:"):
        return None
    encoded = target[len("reply:") :]
    padding = "=" * (-len(encoded) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(encoded + padding).decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    recipient = str(payload.get("recipient") or "").strip().lower()
    if not recipient:
        return None
    return ReplyContext(
        recipient=recipient,
        subject=str(payload.get("subject") or "Re: nullclaw Message"),
        in_reply_to=str(payload.get("in_reply_to") or ""),
        references=str(payload.get("references") or ""),
    )


def main() -> int:
    plugin = ImapConnectorPlugin()
    plugin.run()
    return 0
