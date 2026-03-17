"""One-shot mailbox CLI used by skills and delegated workflows."""

from __future__ import annotations

import json
import sys
import traceback
from typing import Any

from .imap_client import ImapClient
from .smtp_client import SmtpClient


def handle_request(request: dict[str, Any]) -> dict[str, Any]:
    command = request.get("command")
    args = request.get("args", {})
    credentials = request.get("credentials", {})
    security = request.get("security", {})

    imap_creds = credentials.get("imap", {})
    smtp_creds = credentials.get("smtp", {})
    max_body = security.get("maxEmailBodyLength", 50000)
    policy = request.get("policy", {})

    if command in ("list_folders", "list_emails", "read_email", "search_emails", "move_email", "mark_read", "create_folder", "get_thread"):
        if not imap_creds.get("host") or not imap_creds.get("username") or not imap_creds.get("password"):
            return {"success": False, "error": "IMAP credentials not configured"}

        with ImapClient(
            host=imap_creds["host"],
            username=imap_creds["username"],
            password=imap_creds["password"],
            port=imap_creds.get("port", 993),
            tls=imap_creds.get("tls", True),
            max_body_length=max_body,
            policy=policy,
        ) as client:
            if command == "list_folders":
                return {"success": True, "data": client.list_folders()}
            if command == "list_emails":
                return {
                    "success": True,
                    "data": client.list_emails(
                        folder=args.get("folder", "INBOX"),
                        limit=args.get("limit", 20),
                        offset=args.get("offset", 0),
                    ),
                }
            if command == "read_email":
                if not args.get("uid"):
                    return {"success": False, "error": "uid is required"}
                data = client.read_email(uid=args["uid"], folder=args.get("folder", "INBOX"))
                return {
                    "success": True,
                    "data": data,
                    "warnings": data.get("_warnings", []),
                    "injectionScore": data.get("_injection_score", 0.0),
                }
            if command == "search_emails":
                criteria = {}
                for key in ("from_addr", "subject", "since", "before", "body", "unseen", "limit"):
                    if key in args:
                        criteria[key] = args[key]
                return {"success": True, "data": client.search_emails(folder=args.get("folder", "INBOX"), **criteria)}
            if command == "move_email":
                if not args.get("uid") or not args.get("toFolder"):
                    return {"success": False, "error": "uid and toFolder are required"}
                client.move_email(uid=args["uid"], from_folder=args.get("fromFolder", "INBOX"), to_folder=args["toFolder"])
                return {"success": True, "data": {"moved": True}}
            if command == "mark_read":
                if not args.get("uid"):
                    return {"success": False, "error": "uid is required"}
                client.mark_read(uid=args["uid"], folder=args.get("folder", "INBOX"), read=args.get("read", True))
                return {"success": True, "data": {"marked": True}}
            if command == "create_folder":
                if not args.get("name"):
                    return {"success": False, "error": "name is required"}
                client.create_folder(args["name"])
                return {"success": True, "data": {"created": True, "folder": args["name"]}}
            if command == "get_thread":
                if not args.get("uid"):
                    return {"success": False, "error": "uid is required"}
                return {"success": True, "data": client.get_thread(uid=args["uid"], folder=args.get("folder", "INBOX"))}

    if command in ("send_email", "reply_email"):
        if not smtp_creds.get("host") or not smtp_creds.get("username") or not smtp_creds.get("password"):
            return {"success": False, "error": "SMTP credentials not configured"}

        allowed_domains = security.get("allowedRecipientDomains", [])
        smtp = SmtpClient(
            host=smtp_creds["host"],
            username=smtp_creds["username"],
            password=smtp_creds["password"],
            port=smtp_creds.get("port", 587),
            tls=smtp_creds.get("tls", True),
        )

        if command == "send_email":
            if not args.get("to") or not args.get("subject") or not args.get("body"):
                return {"success": False, "error": "to, subject, and body are required"}
            recipients = args["to"] if isinstance(args["to"], list) else [args["to"]]
            valid, violations = SmtpClient.validate_recipients(recipients + list(args.get("cc", [])), allowed_domains)
            if not valid:
                return {"success": False, "error": f"Recipient domain not allowed: {', '.join(violations)}"}
            result = smtp.send_email(
                from_addr=smtp_creds.get("from_address", smtp_creds["username"]),
                to=recipients,
                subject=args["subject"],
                body=args["body"],
                cc=args.get("cc"),
                attachments=args.get("attachments"),
            )
            return {"success": True, "data": result}

        if not args.get("uid") or not args.get("body"):
            return {"success": False, "error": "uid and body are required for reply"}
        if not imap_creds.get("host") or not imap_creds.get("username") or not imap_creds.get("password"):
            return {"success": False, "error": "IMAP credentials needed to read original email for reply"}

        with ImapClient(
            host=imap_creds["host"],
            username=imap_creds["username"],
            password=imap_creds["password"],
            port=imap_creds.get("port", 993),
            tls=imap_creds.get("tls", True),
            max_body_length=max_body,
            policy=policy,
        ) as imap:
            original = imap.read_email(uid=args["uid"], folder=args.get("folder", "INBOX"))

        reply_to = [original.get("from", "")]
        reply_cc = None
        if args.get("replyAll"):
            to_addrs = [item.strip() for item in original.get("to", "").split(",") if item.strip()]
            cc_addrs = [item.strip() for item in original.get("cc", "").split(",") if item.strip()]
            reply_to.extend(item for item in to_addrs if smtp_creds["username"] not in item)
            reply_cc = [item for item in cc_addrs if smtp_creds["username"] not in item] or None

        recipients = list(reply_to) + list(reply_cc or [])
        valid, violations = SmtpClient.validate_recipients(recipients, allowed_domains)
        if not valid:
            return {"success": False, "error": f"Reply recipient domain not allowed: {', '.join(violations)}"}

        orig_msg_id = original.get("message_id", "")
        orig_refs = original.get("references", "")
        references = f"{orig_refs} {orig_msg_id}".strip() if orig_refs else orig_msg_id
        subject = original.get("subject", "")
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"

        result = smtp.send_email(
            from_addr=smtp_creds.get("from_address", smtp_creds["username"]),
            to=reply_to,
            subject=subject,
            body=args["body"],
            cc=reply_cc,
            in_reply_to=orig_msg_id,
            references=references,
        )
        return {"success": True, "data": result}

    return {"success": False, "error": f"Unknown command: {command}"}


def main() -> int:
    try:
        request = json.loads(sys.stdin.read())
        response = handle_request(request)
    except json.JSONDecodeError as exc:
        response = {"success": False, "error": f"Invalid JSON input: {exc}"}
    except Exception as exc:
        response = {"success": False, "error": str(exc), "traceback": traceback.format_exc()}

    sys.stdout.write(json.dumps(response))
    sys.stdout.flush()
    return 0
