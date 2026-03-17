"""IMAP client for mailbox operations and external channel polling."""

from __future__ import annotations

import email
import email.header
import imaplib
import re
from typing import Any

from .sanitizer import EmailSanitizer


class ImapClient:
    def __init__(
        self,
        host: str,
        username: str,
        password: str,
        *,
        port: int = 993,
        tls: bool = True,
        max_body_length: int = 50000,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.tls = tls
        self.username = username
        self.password = password
        self.sanitizer = EmailSanitizer(max_body_length=max_body_length, policy=policy)
        self._conn: imaplib.IMAP4 | imaplib.IMAP4_SSL | None = None

    def __enter__(self) -> "ImapClient":
        self.connect()
        return self

    def __exit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        self.disconnect()

    def connect(self) -> None:
        if self.tls:
            self._conn = imaplib.IMAP4_SSL(self.host, self.port)
        else:
            self._conn = imaplib.IMAP4(self.host, self.port)
        self._conn.login(self.username, self.password)

    def disconnect(self) -> None:
        if self._conn is None:
            return
        try:
            self._conn.logout()
        except Exception:
            pass
        self._conn = None

    @property
    def conn(self) -> imaplib.IMAP4 | imaplib.IMAP4_SSL:
        if self._conn is None:
            raise RuntimeError("Not connected. Use as context manager or call connect().")
        return self._conn

    def list_folders(self) -> list[dict[str, Any]]:
        status, data = self.conn.list()
        if status != "OK":
            raise RuntimeError(f"Failed to list folders: {status}")

        folders: list[dict[str, Any]] = []
        for item in data:
            if item is None:
                continue
            decoded = item.decode("utf-8") if isinstance(item, bytes) else item
            match = re.match(r'\(([^)]*)\)\s+"([^"]+)"\s+"?([^"]+)"?', decoded)
            if match:
                flags_str, delimiter, name = match.groups()
                folders.append(
                    {
                        "name": name.strip('"'),
                        "delimiter": delimiter,
                        "flags": flags_str.split(),
                    }
                )
            else:
                folders.append({"name": decoded, "delimiter": "/", "flags": []})
        return folders

    def list_emails(self, folder: str = "INBOX", limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
        self._select(folder, readonly=True)
        uids = list(reversed(self.search_uids(folder, "ALL")))
        selected = uids[offset : offset + limit]

        emails: list[dict[str, Any]] = []
        for uid in selected:
            raw_header, flags, size = self.fetch_headers(uid)
            if raw_header is None:
                continue
            msg = email.message_from_bytes(raw_header)
            emails.append(
                self.sanitizer.sanitize(
                    {
                        "uid": uid,
                        "folder": folder,
                        "from": self._decode_header(msg.get("From", "")),
                        "to": self._decode_header(msg.get("To", "")),
                        "subject": self._decode_header(msg.get("Subject", "")),
                        "date": msg.get("Date", ""),
                        "message_id": msg.get("Message-ID", ""),
                        "flags": flags,
                        "size": size,
                    }
                )
            )
        return emails

    def read_email(self, uid: str, folder: str = "INBOX") -> dict[str, Any]:
        self._select(folder, readonly=True)
        raw_email = self.fetch_raw_email(uid, folder=folder)
        msg = email.message_from_bytes(raw_email)
        body, body_html, attachments = self._extract_body(msg)

        return self.sanitizer.sanitize(
            {
                "uid": uid,
                "folder": folder,
                "from": self._decode_header(msg.get("From", "")),
                "to": self._decode_header(msg.get("To", "")),
                "cc": self._decode_header(msg.get("Cc", "")),
                "subject": self._decode_header(msg.get("Subject", "")),
                "date": msg.get("Date", ""),
                "message_id": msg.get("Message-ID", ""),
                "in_reply_to": msg.get("In-Reply-To", ""),
                "references": msg.get("References", ""),
                "body": body,
                "body_html": body_html,
                "attachments": attachments,
            }
        )

    def search_emails(self, folder: str = "INBOX", **criteria: Any) -> list[dict[str, Any]]:
        self._select(folder, readonly=True)
        search_parts: list[str] = []
        if criteria.get("from_addr"):
            search_parts.append(f'FROM "{criteria["from_addr"]}"')
        if criteria.get("subject"):
            search_parts.append(f'SUBJECT "{criteria["subject"]}"')
        if criteria.get("since"):
            search_parts.append(f'SINCE {criteria["since"]}')
        if criteria.get("before"):
            search_parts.append(f'BEFORE {criteria["before"]}')
        if criteria.get("body"):
            search_parts.append(f'BODY "{criteria["body"]}"')
        if criteria.get("unseen"):
            search_parts.append("UNSEEN")

        uids = list(reversed(self.search_uids(folder, " ".join(search_parts) if search_parts else "ALL")))
        limit = int(criteria.get("limit", 20))
        return [self.read_email(uid, folder) for uid in uids[:limit]]

    def create_folder(self, folder_name: str) -> bool:
        status, _ = self.conn.create(folder_name)
        if status != "OK":
            raise RuntimeError(f"Failed to create folder: {folder_name}")
        self.conn.subscribe(folder_name)
        return True

    def get_thread(self, uid: str, folder: str = "INBOX") -> dict[str, Any]:
        self._select(folder, readonly=True)
        anchor = self._fetch_thread_headers(uid)
        if not anchor:
            raise RuntimeError(f"Could not fetch email UID {uid}")

        thread_ids = set()
        if anchor["message_id"]:
            thread_ids.add(anchor["message_id"])
        if anchor["in_reply_to"]:
            thread_ids.add(anchor["in_reply_to"])
        thread_ids.update(anchor["references_list"])

        base_subject = self._strip_subject_prefixes(anchor["subject"])
        search_query = f'SUBJECT "{base_subject}"' if base_subject else "ALL"
        candidate_uids = self.search_uids(folder, search_query)

        thread_emails: dict[str, dict[str, Any]] = {uid: anchor}
        for candidate_uid in candidate_uids:
            if candidate_uid == uid:
                continue
            headers = self._fetch_thread_headers(candidate_uid)
            if not headers:
                continue
            if headers["message_id"] in thread_ids or headers["in_reply_to"] in thread_ids:
                thread_emails[candidate_uid] = headers
                if headers["message_id"]:
                    thread_ids.add(headers["message_id"])
                if headers["in_reply_to"]:
                    thread_ids.add(headers["in_reply_to"])
                thread_ids.update(headers["references_list"])
                continue
            if any(reference in thread_ids for reference in headers["references_list"]):
                thread_emails[candidate_uid] = headers
                if headers["message_id"]:
                    thread_ids.add(headers["message_id"])
                thread_ids.update(headers["references_list"])

        return self._build_thread_result(uid, folder, thread_emails)

    def move_email(self, uid: str, from_folder: str, to_folder: str) -> bool:
        self._select(from_folder, readonly=False)
        uid_bytes = uid.encode("utf-8")
        try:
            status, _ = self.conn.uid("MOVE", uid_bytes, to_folder)
            if status == "OK":
                return True
        except Exception:
            pass

        status, _ = self.conn.uid("COPY", uid_bytes, to_folder)
        if status != "OK":
            raise RuntimeError(f"Failed to copy email to {to_folder}")
        self.conn.uid("STORE", uid_bytes, "+FLAGS", "(\\Deleted)")
        self.conn.expunge()
        return True

    def mark_read(self, uid: str, folder: str = "INBOX", read: bool = True) -> bool:
        self._select(folder, readonly=False)
        uid_bytes = uid.encode("utf-8")
        flag_op = "+FLAGS" if read else "-FLAGS"
        status, _ = self.conn.uid("STORE", uid_bytes, flag_op, "(\\Seen)")
        return status == "OK"

    def search_unseen_uids(self, folder: str = "INBOX") -> list[str]:
        return self.search_uids(folder, "UNSEEN")

    def search_uids(self, folder: str, query: str) -> list[str]:
        self._select(folder, readonly=True)
        status, data = self.conn.uid("SEARCH", None, query)
        if status != "OK":
            raise RuntimeError(f"Search failed: {status}")
        raw = data[0]
        if not raw:
            return []
        return [item.decode("utf-8") if isinstance(item, bytes) else str(item) for item in raw.split()]

    def fetch_headers(self, uid: str) -> tuple[bytes | None, list[str], int]:
        uid_bytes = uid.encode("utf-8")
        status, data = self.conn.uid("FETCH", uid_bytes, "(FLAGS RFC822.HEADER RFC822.SIZE)")
        if status != "OK" or not data:
            return None, [], 0

        raw_header: bytes | None = None
        flags: list[str] = []
        size = 0

        for part in data:
            if not isinstance(part, tuple):
                continue
            header_info = part[0].decode("utf-8") if isinstance(part[0], bytes) else str(part[0])
            raw_header = part[1]
            flags_match = re.search(r"FLAGS \(([^)]*)\)", header_info)
            if flags_match:
                flags = flags_match.group(1).split()
            size_match = re.search(r"RFC822\.SIZE (\d+)", header_info)
            if size_match:
                size = int(size_match.group(1))

        return raw_header, flags, size

    def fetch_raw_email(self, uid: str, *, folder: str = "INBOX") -> bytes:
        self._select(folder, readonly=True)
        uid_bytes = uid.encode("utf-8")
        status, data = self.conn.uid("FETCH", uid_bytes, "(RFC822)")
        if status != "OK" or not data:
            raise RuntimeError(f"Failed to fetch email UID {uid}")

        for part in data:
            if isinstance(part, tuple):
                return part[1]
        raise RuntimeError(f"No data for email UID {uid}")

    def _fetch_thread_headers(self, uid: str) -> dict[str, Any] | None:
        uid_bytes = uid.encode("utf-8")
        status, data = self.conn.uid("FETCH", uid_bytes, "(RFC822.HEADER)")
        if status != "OK" or not data:
            return None

        raw_header = None
        for part in data:
            if isinstance(part, tuple):
                raw_header = part[1]
        if raw_header is None:
            return None

        msg = email.message_from_bytes(raw_header)
        refs_raw = msg.get("References", "")
        return {
            "uid": uid,
            "from": self._decode_header(msg.get("From", "")),
            "to": self._decode_header(msg.get("To", "")),
            "subject": self._decode_header(msg.get("Subject", "")),
            "date": msg.get("Date", ""),
            "message_id": msg.get("Message-ID", ""),
            "in_reply_to": msg.get("In-Reply-To", ""),
            "references_list": [item.strip() for item in refs_raw.split() if item.strip()],
        }

    def _build_thread_result(self, anchor_uid: str, folder: str, thread_emails: dict[str, dict[str, Any]]) -> dict[str, Any]:
        msg_id_to_uid = {
            headers["message_id"]: uid
            for uid, headers in thread_emails.items()
            if headers.get("message_id")
        }

        nodes: list[dict[str, Any]] = []
        roots: list[str] = []
        for uid, headers in thread_emails.items():
            parent_uid = None
            if headers["in_reply_to"] and headers["in_reply_to"] in msg_id_to_uid:
                parent_uid = msg_id_to_uid[headers["in_reply_to"]]
            node = {
                "uid": uid,
                "from": self.sanitizer._sanitize_header(headers["from"]),
                "subject": self.sanitizer._sanitize_header(headers["subject"]),
                "date": headers["date"],
                "message_id": headers["message_id"],
                "parent_uid": parent_uid,
                "is_anchor": uid == anchor_uid,
            }
            nodes.append(node)
            if parent_uid is None:
                roots.append(uid)

        nodes.sort(key=lambda node: node["date"])
        children: dict[str, list[str]] = {}
        for node in nodes:
            if node["parent_uid"]:
                children.setdefault(node["parent_uid"], []).append(node["uid"])

        by_uid = {node["uid"]: node for node in nodes}

        def build_tree(node_uid: str, depth: int = 0) -> dict[str, Any]:
            node = dict(by_uid[node_uid])
            node["depth"] = depth
            node["replies"] = [build_tree(child_uid, depth + 1) for child_uid in children.get(node_uid, [])]
            return node

        thread_tree = [build_tree(root_uid) for root_uid in roots] if roots else []
        if not thread_tree:
            thread_tree = [{**node, "depth": 0, "replies": []} for node in nodes]

        return {
            "folder": folder,
            "anchor_uid": anchor_uid,
            "total_messages": len(nodes),
            "thread": thread_tree,
            "flat": nodes,
        }

    def _extract_body(self, msg: email.message.Message) -> tuple[str, str, list[dict[str, Any]]]:
        body = ""
        body_html = ""
        attachments: list[dict[str, Any]] = []

        if msg.is_multipart():
            for part in msg.walk():
                content_disposition = str(part.get("Content-Disposition", ""))
                content_type = part.get_content_type()

                if "attachment" in content_disposition:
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
            payload = msg.get_payload(decode=True)
            if payload:
                charset = msg.get_content_charset() or "utf-8"
                decoded = payload.decode(charset, errors="replace")
                if msg.get_content_type() == "text/html":
                    body_html = decoded
                else:
                    body = decoded

        return body, body_html, attachments

    def _select(self, folder: str, *, readonly: bool) -> None:
        status, _ = self.conn.select(folder, readonly=readonly)
        if status != "OK":
            raise RuntimeError(f"Failed to select folder: {folder}")

    @staticmethod
    def _strip_subject_prefixes(subject: str) -> str:
        return re.sub(r"^(?:(?:Re|Fwd|Fw)\s*:\s*)+", "", subject, flags=re.IGNORECASE).strip()

    @staticmethod
    def _decode_header(value: str) -> str:
        if not value:
            return ""
        decoded_parts = email.header.decode_header(value)
        parts = []
        for part, charset in decoded_parts:
            if isinstance(part, bytes):
                parts.append(part.decode(charset or "utf-8", errors="replace"))
            else:
                parts.append(part)
        return "".join(parts)
