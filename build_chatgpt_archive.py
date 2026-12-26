#!/usr/bin/env python3
"""Build a portable, auditable archive from a ChatGPT data export.

The source export is treated as read-only. The output contains:
- per-conversation Markdown and HTML (canonical branch + alternate nodes)
- CSV tables for conversations, messages, attachments, assets, and candidates
- a SQLite database with full-text search
- a browser-searchable HTML index
- asset copies with restored names where the export provides them
- data-quality and reproducibility notes
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import math
import mimetypes
import os
import re
import shutil
import sqlite3
import sys
import unicodedata
from urllib.parse import quote
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


WINDOWS_RESERVED = {
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$",
    *(f"{device}{digit}" for device in ("COM", "LPT") for digit in "¹²³"),
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


TOPICS: dict[str, tuple[str, ...]] = {
    "Learning": ("study", "learn", "example", "学习", "练习"),
    "Work": ("meeting", "project", "deadline", "工作", "项目"),
    "Technology": ("python", "software", "database", "软件", "程序"),
    "Daily life": ("recipe", "travel", "日常", "旅行"),
}


CANDIDATE_PATTERNS: dict[str, tuple[str, ...]] = {
    "background": (
        r"\b(?:i am|i'm|i have|i study|i studied|i work|i worked|my (?:degree|background|experience|education|university))\b",
        r"(?:我是|我在.{0,30}(?:学习|读|工作)|我的(?:专业|背景|经历|学历|学校|课程|学位|实习))",
    ),
    "preference": (
        r"\b(?:i prefer|i want|i need|please (?:do|don't)|my preference|i would like)\b",
        r"(?:我希望|我想要|我需要|我更喜欢|我倾向|请.{0,20}(?:不要|必须|务必|需要)|不要.{0,20}(?:编造|省略))",
    ),
    "decision": (
        r"\b(?:decided|decision|final(?:ly)?|we will|use .{0,30} instead|include|exclude|selected|chosen)\b",
        r"(?:决定|确定|最终|采用|改为|不再|选择|排除|纳入|保留|结论|按.{0,20}执行)",
    ),
    "constraint": (
        r"\b(?:must|cannot|can't|required|deadline|limit|only|do not|should not|no later than)\b",
        r"(?:不能|必须|截止|限制|要求|只有|不得|不允许|务必|最晚)",
    ),
    "goal": (
        r"\b(?:goal|plan|aim|intend|priority|apply for|prepare for|want to|need to finish)\b",
        r"(?:目标|计划|准备|希望|打算|优先|申请|完成|下一步)",
    ),
    "experience_evidence": (
        r"\b(?:i (?:led|built|developed|analysed|analyzed|completed|won|received|designed|managed)|my (?:project|patent|award|scholarship|internship))\b",
        r"(?:我(?:负责|完成|设计|分析|开发|获得|赢得|参与)|我的(?:专利|奖项|奖学金|实习|项目))",
    ),
}


@dataclass
class AssetRecord:
    asset_id: str
    source_name: str
    original_name: str
    size_bytes: int
    mime_type: str
    relative_path: str
    sha256: str
    referenced_count: int = 0


class PrivateParser(argparse.ArgumentParser):
    def error(self, message):
        # argparse normally repeats unknown arguments, including private paths.
        self.exit(2, "Invalid command arguments. See --help for usage.\n")


def parse_args() -> argparse.Namespace:
    parser = PrivateParser(description="Build a private, offline archive from an unpacked ChatGPT export")
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--timezone", default="UTC")
    parser.add_argument("--skip-assets", action="store_true")
    return parser.parse_args()


class InvalidExport(ValueError):
    """Messages contain only fixed diagnostic text, never user-supplied values."""


def unique_fields(items):
    # Duplicate object keys are otherwise silently discarded by json.load.
    record = dict(items)
    if len(record) != len(items):
        raise InvalidExport("Duplicate JSON key in source. Check the original export.")
    return record


def json_load(path: Path) -> Any:
    with path.open("r", encoding="utf-8-sig") as handle:
        return json.load(handle, object_pairs_hook=unique_fields)


def check_timestamp_fields(item, tz):
    for key in ("create_time", "update_time"):
        value = item.get(key)
        if value is not None and (isinstance(value, bool) or not timestamp_iso(value, tz)):
            raise InvalidExport(f"Expected a Unix timestamp or null in {key}")


def validate_record(record, ids, message_ids, tz):
    if not isinstance(record, dict):
        raise InvalidExport("Expected a conversation object")
    for key in ("id", "conversation_id", "title", "default_model_slug"):
        if record.get(key) is not None and not isinstance(record[key], str):
            raise InvalidExport(f"Expected a string or null in {key}")
    cid = record.get("id") or record.get("conversation_id")
    if not isinstance(cid, str) or not cid.strip():
        raise InvalidExport("Expected a non-empty conversation identifier")
    if cid in ids:
        raise InvalidExport("Duplicate conversation identifier in export")
    ids.add(cid)
    check_timestamp_fields(record, tz)
    if record.get("current_node") is not None and not isinstance(record["current_node"], str):
        raise InvalidExport("Expected a string or null in current_node")
    mapping = record.get("mapping")
    if not isinstance(mapping, dict):
        raise InvalidExport("Expected a mapping object in every conversation")
    for node_id, node in mapping.items():
        if not node_id.strip() or not isinstance(node, dict):
            raise InvalidExport("Expected a mapping of non-empty node IDs to objects")
        if node.get("parent") is not None and not isinstance(node["parent"], str):
            raise InvalidExport("Expected a string or null in parent")
        if node.get("children") is not None and not isinstance(node["children"], list):
            raise InvalidExport("Expected an array in children")
        message = node.get("message")
        if message is None:  # Placeholder nodes occur at the root of real exports.
            continue
        if not isinstance(message, dict) or not message:
            raise InvalidExport("Expected a non-empty message object or null")
        mid = node_id if message.get("id") is None else message["id"]
        if not isinstance(mid, str) or not mid.strip():
            raise InvalidExport("Expected a non-empty message identifier")
        if mid in message_ids:
            raise InvalidExport("Duplicate message identifier in export")
        message_ids.add(mid)
        check_timestamp_fields(message, tz)
        for key in ("content", "author", "metadata"):
            if message.get(key) is not None and not isinstance(message[key], dict):
                raise InvalidExport(f"Expected an object in message.{key}")
        parts = (message.get("content") or {}).get("parts")
        if parts is not None and not isinstance(parts, list):
            raise InvalidExport("Expected an array in message.content.parts")
        attachments = (message.get("metadata") or {}).get("attachments")
        if attachments is not None and not isinstance(attachments, list):
            raise InvalidExport("Expected an array in message.metadata.attachments")
        for attachment in attachments or []:
            if isinstance(attachment, dict) and attachment.get("size") is not None:
                size = attachment["size"]
                if not isinstance(size, (int, str)) or not str(size).isdecimal() or int(size) >= 2**63:
                    raise InvalidExport("Invalid attachment size")


def finite_number(text):
    value = float(text)
    if not math.isfinite(value):
        raise InvalidExport("Invalid non-finite JSON number")
    return value


def read_shard(path, order, ids, message_ids, tz):
    # Decode each array element independently so syntax and duplicate-key errors
    # have the same one-based location as structural errors. Never echo raw data.
    label = path.name if re.fullmatch(r"conversations(?:-[0-9]+)?\.json", path.name) else f"shard {order}"
    decoder = json.JSONDecoder(object_pairs_hook=unique_fields, parse_constant=finite_number, parse_float=finite_number)
    whitespace = re.compile(r"[ \t\n\r]*")
    location = label
    try:
        text = path.read_text(encoding="utf-8-sig")
        # JSON decoders may accept a lone escaped surrogate. Check only records
        # containing possible surrogate escapes before writing any archive files.
        surrogate_escape = re.compile(r"\\u[dD][89a-fA-F]")
        pos = whitespace.match(text).end()
        if text[pos:pos+1] != "[":
            raise InvalidExport("Expected a JSON array of conversations")
        pos = whitespace.match(text, pos+1).end()
        number = 1
        if text[pos:pos+1] != "]":
            while True:
                location = f"{label}, record {number}"
                record, end = decoder.raw_decode(text, pos)
                if surrogate_escape.search(text, pos, end):
                    json.dumps(record, ensure_ascii=False).encode("utf-8")
                validate_record(record, ids, message_ids, tz)
                yield record
                pos = whitespace.match(text, end).end()
                if text[pos:pos+1] == "]":
                    break
                if text[pos:pos+1] != ",":
                    raise InvalidExport("Expected a comma or closing bracket after the conversation")
                number += 1
                pos = whitespace.match(text, pos+1).end()
        if whitespace.match(text, pos+1).end() != len(text):
            raise InvalidExport("Unexpected content after the conversation array")
    except InvalidExport as error:
        raise SystemExit(f"{location}: {error}") from None
    except json.JSONDecodeError as error:
        raise SystemExit(f"{location}: Invalid JSON at line {error.lineno}, column {error.colno}") from None
    except UnicodeError:
        raise SystemExit(f"{location}: Expected valid UTF-8 text") from None
    except (ArithmeticError, ValueError, RecursionError):
        raise SystemExit(f"{location}: Invalid or excessively nested JSON value") from None
    except OSError:
        raise SystemExit(f"{label}: Cannot read the export file. Check permissions.") from None


def json_dump(path: Path, value: Any, *, indent: int = 2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=indent)
        handle.write("\n")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def safe_name(value: str, fallback: str = "untitled", max_len: int = 120) -> str:
    value = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", "_", value or "")
    value = re.sub(r"\s+", " ", value).strip(" .")
    if not value:
        value = fallback
    value = unicodedata.normalize("NFC", value)
    if value.split(".", 1)[0].rstrip().upper() in WINDOWS_RESERVED:
        value = "_" + value
    # A single filename has a byte limit on Unix. Also leave room for the
    # surrounding directory, extension and digest on older Windows systems.
    if len(value.encode("utf-8")) > max_len:
        suffix = Path(value).suffix
        if len(suffix.encode("utf-8")) > 16:
            suffix = ""
        keep = max_len - len(suffix.encode("utf-8"))
        value = value.encode("utf-8")[:keep].decode("utf-8", errors="ignore").rstrip(" .") + suffix
    return value or fallback


def slug(value: str, fallback: str = "untitled", max_len: int = 80) -> str:
    value = safe_name(value, fallback=fallback, max_len=max_len)
    value = re.sub(r"[^\w\-.\u3400-\u9fff]+", "-", value, flags=re.UNICODE)
    return value.strip("-._") or fallback


def timestamp_iso(value: Any, tz: ZoneInfo) -> str:
    if value is None:
        return ""
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).astimezone(tz).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def timestamp_date(value: Any, tz: ZoneInfo) -> str:
    iso = timestamp_iso(value, tz)
    return iso[:10] if iso else "unknown-date"


def scalar_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, dict):
        for key in ("text", "caption", "title", "name"):
            if isinstance(value.get(key), str) and value[key].strip():
                return value[key]
        pointer = value.get("asset_pointer") or value.get("image_asset_pointer")
        if pointer:
            return f"[asset pointer: {pointer}]"
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    if isinstance(value, list):
        return "\n".join(filter(None, (scalar_text(item) for item in value)))
    return repr(value)


def message_text(message: dict[str, Any]) -> str:
    content = message.get("content") or {}
    parts = content.get("parts")
    if parts is not None:
        text = "\n".join(filter(None, (scalar_text(part) for part in parts)))
        if text:
            return text
    for key in ("text", "result", "summary"):
        text = scalar_text(content.get(key))
        if text:
            return text
    return ""


def magic_mime(path: Path) -> str:
    with path.open("rb") as handle:
        head = handle.read(32)
    signatures = [
        (b"%PDF-", "application/pdf"),
        (b"\x89PNG\r\n\x1a\n", "image/png"),
        (b"\xff\xd8\xff", "image/jpeg"),
        (b"GIF87a", "image/gif"),
        (b"GIF89a", "image/gif"),
        (b"PK\x03\x04", "application/zip"),
        (b"RIFF", "application/octet-stream"),
    ]
    for signature, mime in signatures:
        if head.startswith(signature):
            return mime
    return "application/octet-stream"


def canonical_node_ids(conversation: dict[str, Any]) -> set[str]:
    mapping = conversation.get("mapping") or {}
    current = conversation.get("current_node")
    result: set[str] = set()
    seen: set[str] = set()
    while current and current in mapping and current not in seen:
        seen.add(current)
        node = mapping.get(current) or {}
        if node.get("message"):
            result.add(current)
        current = node.get("parent")
    return result


def node_depth(node_id: str, mapping: dict[str, Any]) -> int:
    depth = 0
    seen: set[str] = set()
    current = node_id
    while current in mapping and current not in seen:
        seen.add(current)
        parent = (mapping.get(current) or {}).get("parent")
        if not parent:
            break
        depth += 1
        current = parent
    return depth


def topic_scores(text: str) -> dict[str, int]:
    lowered = text.casefold()
    scores: dict[str, int] = {}
    for topic, terms in TOPICS.items():
        score = sum(lowered.count(term.casefold()) for term in terms)
        if score:
            scores[topic] = score
    return scores


def candidate_scores(text: str) -> dict[str, int]:
    lowered = text.casefold()
    scores: dict[str, int] = {}
    for kind, patterns in CANDIDATE_PATTERNS.items():
        hits = sum(len(re.findall(pattern, lowered, flags=re.IGNORECASE | re.DOTALL)) for pattern in patterns)
        if hits:
            length_bonus = 1 if 80 <= len(text) <= 2500 else 0
            scores[kind] = hits * 3 + length_bonus
    return scores


def excerpt(text: str, limit: int = 360) -> str:
    compact = re.sub(r"\s+", " ", text).strip()
    return compact if len(compact) <= limit else compact[: limit - 1].rstrip() + "…"


def attachment_key(name: str) -> str:
    return unicodedata.normalize("NFC", name.strip()).casefold()


def prepare_assets(
    source: Path, output: Path, skip_assets: bool
) -> tuple[list[AssetRecord], dict[str, AssetRecord],
           dict[tuple[str, int], list[AssetRecord]], dict[str, list[AssetRecord]]]:
    name_map_path = source / "conversation_asset_file_names.json"
    try:
        name_map = json_load(name_map_path) if name_map_path.exists() else {}
    except InvalidExport as error:
        raise SystemExit(f"conversation_asset_file_names.json: {error}") from None
    except (ValueError, RecursionError):
        raise SystemExit("Invalid JSON in conversation_asset_file_names.json") from None
    if not isinstance(name_map, dict):
        raise SystemExit("Expected an object in conversation_asset_file_names.json")
    asset_dir = output / "assets"
    asset_dir.mkdir(parents=True, exist_ok=True)
    records: list[AssetRecord] = []
    by_id: dict[str, AssetRecord] = {}
    by_name_size: dict[tuple[str, int], list[AssetRecord]] = defaultdict(list)
    by_name: dict[str, list[AssetRecord]] = defaultdict(list)
    used_names: set[str] = set()
    for path in sorted(source.glob("*.dat"), key=lambda p: p.name.casefold()):
        original = str(name_map.get(path.name) or path.name)
        try:
            guessed_mime = mimetypes.guess_type(original)[0] or magic_mime(path)
        except ValueError:
            guessed_mime = magic_mime(path)
        original_safe = safe_name(original, fallback=path.stem)
        target_name = safe_name(f"{path.stem}__{original_safe}", fallback=path.name, max_len=124)
        candidate = target_name
        serial = 2
        while candidate.casefold() in used_names:
            base = Path(target_name).stem
            suffix = Path(target_name).suffix
            candidate = f"{base}__{serial}{suffix}"
            serial += 1
        used_names.add(candidate.casefold())
        target = asset_dir / candidate
        if not skip_assets:
            with path.open("rb") as src, target.open("xb") as dest:
                shutil.copyfileobj(src, dest)
            digest = sha256_file(target)
        else:
            digest = sha256_file(path)
        record = AssetRecord(
            asset_id=path.stem,
            source_name=path.name,
            original_name=original,
            size_bytes=path.stat().st_size,
            mime_type=guessed_mime,
            relative_path="" if skip_assets else target.relative_to(output).as_posix(),
            sha256=digest,
        )
        records.append(record)
        by_id[record.asset_id] = record
        key_name = attachment_key(original)
        by_name_size[(key_name, record.size_bytes)].append(record)
        by_name[key_name].append(record)
    return records, by_id, by_name_size, by_name


def match_attachment(
    attachment: dict[str, Any],
    by_id: dict[str, AssetRecord],
    by_name_size: dict[tuple[str, int], list[AssetRecord]],
    by_name: dict[str, list[AssetRecord]],
) -> tuple[AssetRecord | None, str, str]:
    attachment_id = str(attachment.get("id") or "")
    name = attachment_key(str(attachment.get("name") or ""))
    try:
        size = int(attachment.get("size"))
    except (TypeError, ValueError):
        size = -1
    if attachment_id in by_id:
        if size >= 0 and by_id[attachment_id].size_bytes != size:
            return None, "id_size_conflict", "missing"
        return by_id[attachment_id], "exact_id", "matched"
    candidates = by_name_size.get((name, size), []) if name and size >= 0 else []
    if len(candidates) == 1:
        return candidates[0], "name_and_size", "matched"
    if len(candidates) > 1:
        return None, "name_and_size", "ambiguous"
    # A size alone cannot identify a file. A known size mismatch must
    # not fall back to a same-name file from an unrelated conversation.
    if size < 0 and name:
        candidates = by_name.get(name, [])
        if len(candidates) == 1:
            return candidates[0], "unique_name", "matched"
        if len(candidates) > 1:
            return None, "name", "ambiguous"
    return None, "none", "missing"


def spreadsheet_cell(value: Any) -> Any:
    # Spreadsheet previews should not evaluate text from conversations.
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        return "'" + value
    return value


def markdown_label(value: Any) -> str:
    # The label is one line, even for multiline conversation titles.
    text = " ".join(str(value).split())
    return re.sub(r"([\\`*_{}\[\]()#!|])", r"\\\1", html.escape(text, quote=False))


def markdown_message(text: str) -> str:
    if not text:
        return "_[No textual content]_"
    fence = "`" * max(3, max((len(run) + 1 for run in re.findall(r"`+", text)), default=0))
    return f"{fence}text\n{text}\n{fence}"


def write_csv(path: Path, fieldnames: list[str], rows: Iterable[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow({key: spreadsheet_cell(row.get(key, "")) for key in fieldnames})


def role_label(role: str, content_type: str) -> str:
    labels = {"user": "User", "assistant": "Assistant", "system": "System", "tool": "Tool"}
    base = labels.get(role, role.title() if role else "Unknown")
    return f"{base} · {content_type}" if content_type and content_type != "text" else base


def build_markdown(
    conversation: dict[str, Any],
    rows: list[dict[str, Any]],
    attachment_rows_by_message: dict[str, list[dict[str, Any]]],
    output_path: Path,
    archive_root: Path,
) -> None:
    title = markdown_label(conversation.get("title") or "Untitled conversation")
    # A missing or skewed timestamp must not place the reply before its parent.
    canonical = sorted((row for row in rows if row["is_canonical"]), key=lambda row: row["depth"])
    alternate = [row for row in rows if not row["is_canonical"]]
    cid = conversation.get("id") or conversation.get("conversation_id")
    lines = [
        f"# {title}", "",
        f"- Conversation ID: {markdown_label(cid)}",
        f"- Created: {conversation.get('_create_iso') or 'unknown'}",
        f"- Updated: {conversation.get('_update_iso') or 'unknown'}",
        f"- Default model: {markdown_label(conversation.get('default_model_slug') or 'unknown')}",
        f"- Current branch messages: {len(canonical)}",
        f"- Alternate-branch messages: {len(alternate)}",
        "", "## Current branch", "",
    ]
    for branch in (canonical, alternate):
        if branch is alternate and alternate:
            lines.extend(["---", "", "## Alternate branches and non-current nodes", ""])
        for row in branch:
            label = markdown_label(role_label(row["role"], row["content_type"]))
            lines.extend([
                f'<a id="msg-{quote(row["message_id"], safe="")}"></a>',
                f"### {label} — {row['create_iso'] or 'unknown time'}", "",
            ])
            if branch is alternate:
                lines.extend([f"Parent node: {markdown_label(row['parent_id'] or 'none')} · "
                              f"Node ID: {markdown_label(row['message_id'])}", ""])
            lines.extend([markdown_message(row["text"]), ""])
            for att in attachment_rows_by_message.get(row["message_id"], []):
                name = markdown_label(att["name"] or att["attachment_id"] or "attachment")
                if att.get("asset_relative_path"):
                    target = archive_root / att["asset_relative_path"]
                    rel = quote(os.path.relpath(target, output_path.parent).replace(os.sep, "/"))
                    lines.append(f"- Attachment: [{name}]({rel}) ({att['match_status']}, {att['match_method']})")
                else:
                    lines.append(f"- Attachment: {name} ({att['match_status']}, no local copy)")
            if attachment_rows_by_message.get(row["message_id"]):
                lines.append("")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8", newline="\n")


def build_conversation_html(
    conversation: dict[str, Any],
    rows: list[dict[str, Any]],
    attachment_rows_by_message: dict[str, list[dict[str, Any]]],
    output_path: Path,
    archive_root: Path,
) -> None:
    title = str(conversation.get("title") or "Untitled conversation")
    # A missing or skewed timestamp must not place the reply before its parent.
    canonical = sorted((row for row in rows if row["is_canonical"]), key=lambda row: row["depth"])
    alternate = [row for row in rows if not row["is_canonical"]]

    def render_message(row: dict[str, Any]) -> str:
        attachments: list[str] = []
        for att in attachment_rows_by_message.get(row["message_id"], []):
            name = html.escape(att.get("name") or att.get("attachment_id") or "attachment")
            if att.get("asset_relative_path"):
                target = archive_root / att["asset_relative_path"]
                rel = os.path.relpath(target, output_path.parent).replace(os.sep, "/")
                attachments.append(f'<li><a download href="{quote(rel)}">{name}</a> <small>{html.escape(att["match_method"])}</small></li>')
            else:
                attachments.append(f"<li>{name} <small>{html.escape(att['match_status'])}; no local copy</small></li>")
        att_html = f"<ul class=\"attachments\">{''.join(attachments)}</ul>" if attachments else ""
        return (
            f'<article class="message {html.escape(row["role"] or "unknown")}" id="msg-{html.escape(row["message_id"])}">'
            f'<header>{html.escape(role_label(row["role"], row["content_type"]))}<time>{html.escape(row["create_iso"] or "unknown time")}</time></header>'
            f'<pre>{html.escape(row["text"] or "[No textual content]")}</pre>{att_html}</article>'
        )

    body = "".join(render_message(row) for row in canonical)
    if not body:
        body = ("<p>There is no current branch. Expand Alternate branches to see saved messages.</p>"
                if alternate else "<p>This conversation contains no messages.</p>")
    alt = "".join(render_message(row) for row in alternate)
    unit = "message" if len(alternate) == 1 else "messages"
    alt_section = f'<details><summary>Alternate branches ({len(alternate)} {unit})</summary>{alt}</details>' if alternate else ""
    document = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="referrer" content="no-referrer">
<title>{html.escape(title)}</title>
<style>
body{{font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;max-width:980px;margin:0 auto;padding:28px;background:#f6f7fb;color:#172033}}
a{{color:#185abc}} .meta{{color:#5d687a}} .message{{background:#fff;border:1px solid #dde2eb;border-radius:12px;margin:16px 0;padding:16px;box-shadow:0 1px 2px #0000000d}}
.message.user{{border-left:5px solid #185abc}} .message.assistant{{border-left:5px solid #16825d}} header{{font-weight:700;display:flex;justify-content:space-between;gap:16px}}
time,small{{font-weight:400;color:#6b7280}} pre{{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;line-height:1.55;margin-bottom:0}} details{{margin-top:30px}} summary{{cursor:pointer;font-weight:700}}
body{{overflow-wrap:anywhere}}header{{flex-wrap:wrap;gap:4px 16px}}time{{min-width:0}}
@media(max-width:600px){{body{{padding:16px}}h1{{font-size:1.5rem}}}}
</style></head><body>
<p><a href="../index.html">← Archive index</a></p><h1>{html.escape(title)}</h1>
<p class="meta">Conversation ID: <code>{html.escape(str(conversation.get('id') or conversation.get('conversation_id') or ''))}</code><br>Created: {html.escape(conversation.get('_create_iso') or 'unknown')} · Updated: {html.escape(conversation.get('_update_iso') or 'unknown')} · Default model: {html.escape(conversation.get('default_model_slug') or 'unknown')}</p>
<h2>Current branch</h2>{body}{alt_section}</body></html>"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(document, encoding="utf-8", newline="\n")


def create_database(
    path: Path,
    conversations: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    attachments: list[dict[str, Any]],
    assets: list[AssetRecord],
    topic_rows: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    build_meta: dict[str, Any],
) -> str:
    if path.exists():
        raise SystemExit("Use an empty output directory")
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.executescript(
        """
        CREATE TABLE conversations (
          conversation_id TEXT PRIMARY KEY, title TEXT, create_time REAL, create_iso TEXT,
          update_time REAL, update_iso TEXT, default_model_slug TEXT, is_archived INTEGER,
          is_starred INTEGER, is_read_only INTEGER, current_node TEXT,
          message_count_all INTEGER, message_count_canonical INTEGER,
          user_message_count INTEGER, assistant_message_count INTEGER,
          markdown_path TEXT, html_path TEXT
        );
        CREATE TABLE messages (
          message_id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id),
          parent_id TEXT, child_ids_json TEXT, role TEXT, author_name TEXT,
          create_time REAL, create_iso TEXT, update_time REAL, update_iso TEXT,
          content_type TEXT, text TEXT, model_slug TEXT, is_canonical INTEGER,
          depth INTEGER, content_json TEXT, metadata_json TEXT
        );
        CREATE INDEX idx_messages_conversation ON messages(conversation_id);
        CREATE INDEX idx_messages_time ON messages(create_time);
        CREATE INDEX idx_messages_role ON messages(role);
        CREATE TABLE attachments (
          attachment_row_id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL,
          message_id TEXT NOT NULL REFERENCES messages(message_id), attachment_id TEXT,
          name TEXT, mime_type TEXT, size_bytes INTEGER, asset_id TEXT,
          asset_relative_path TEXT, match_status TEXT, match_method TEXT,
          raw_json TEXT
        );
        CREATE INDEX idx_attachments_message ON attachments(message_id);
        CREATE TABLE assets (
          asset_id TEXT PRIMARY KEY, source_name TEXT, original_name TEXT,
          size_bytes INTEGER, mime_type TEXT, relative_path TEXT, sha256 TEXT,
          referenced_count INTEGER
        );
        CREATE TABLE conversation_topics (
          conversation_id TEXT NOT NULL REFERENCES conversations(conversation_id),
          topic TEXT NOT NULL, score INTEGER NOT NULL,
          PRIMARY KEY (conversation_id, topic)
        );
        CREATE TABLE knowledge_candidates (
          candidate_id INTEGER PRIMARY KEY AUTOINCREMENT, candidate_type TEXT,
          score INTEGER, conversation_id TEXT, message_id TEXT, create_iso TEXT,
          title TEXT, excerpt TEXT, text TEXT, source_link TEXT
        );
        CREATE TABLE build_meta (key TEXT PRIMARY KEY, value_json TEXT);
        """
    )
    conversation_fields = [
        "conversation_id", "title", "create_time", "create_iso", "update_time", "update_iso",
        "default_model_slug", "is_archived", "is_starred", "is_read_only", "current_node",
        "message_count_all", "message_count_canonical", "user_message_count",
        "assistant_message_count", "markdown_path", "html_path",
    ]
    connection.executemany(
        f"INSERT INTO conversations ({','.join(conversation_fields)}) VALUES ({','.join('?' for _ in conversation_fields)})",
        ([row.get(field) for field in conversation_fields] for row in conversations),
    )
    message_fields = [
        "message_id", "conversation_id", "parent_id", "child_ids_json", "role", "author_name",
        "create_time", "create_iso", "update_time", "update_iso", "content_type", "text",
        "model_slug", "is_canonical", "depth", "content_json", "metadata_json",
    ]
    connection.executemany(
        f"INSERT INTO messages ({','.join(message_fields)}) VALUES ({','.join('?' for _ in message_fields)})",
        ([row.get(field) for field in message_fields] for row in messages),
    )
    attachment_fields = [
        "attachment_row_id", "conversation_id", "message_id", "attachment_id", "name",
        "mime_type", "size_bytes", "asset_id", "asset_relative_path", "match_status",
        "match_method", "raw_json",
    ]
    connection.executemany(
        f"INSERT INTO attachments ({','.join(attachment_fields)}) VALUES ({','.join('?' for _ in attachment_fields)})",
        ([row.get(field) for field in attachment_fields] for row in attachments),
    )
    connection.executemany(
        "INSERT INTO assets VALUES (?,?,?,?,?,?,?,?)",
        ((a.asset_id, a.source_name, a.original_name, a.size_bytes, a.mime_type, a.relative_path, a.sha256, a.referenced_count) for a in assets),
    )
    connection.executemany(
        "INSERT INTO conversation_topics VALUES (?,?,?)",
        ((row["conversation_id"], row["topic"], row["score"]) for row in topic_rows),
    )
    candidate_fields = ["candidate_type", "score", "conversation_id", "message_id", "create_iso", "title", "excerpt", "text", "source_link"]
    connection.executemany(
        f"INSERT INTO knowledge_candidates ({','.join(candidate_fields)}) VALUES ({','.join('?' for _ in candidate_fields)})",
        ([row.get(field) for field in candidate_fields] for row in candidates),
    )
    connection.executemany(
        "INSERT INTO build_meta VALUES (?,?)",
        ((key, json.dumps(value, ensure_ascii=False, sort_keys=True)) for key, value in build_meta.items()),
    )
    tokenizer = "trigram"
    try:
        connection.execute("CREATE VIRTUAL TABLE messages_fts USING fts5(message_id UNINDEXED, conversation_id UNINDEXED, title, role, text, tokenize='trigram')")
    except sqlite3.OperationalError:
        tokenizer = "unicode61"
        connection.execute("CREATE VIRTUAL TABLE messages_fts USING fts5(message_id UNINDEXED, conversation_id UNINDEXED, title, role, text, tokenize='unicode61 remove_diacritics 2')")
    titles = {row["conversation_id"]: row["title"] for row in conversations}
    connection.executemany(
        "INSERT INTO messages_fts (message_id, conversation_id, title, role, text) VALUES (?,?,?,?,?)",
        ((row["message_id"], row["conversation_id"], titles.get(row["conversation_id"], ""), row["role"], row["text"]) for row in messages),
    )
    connection.commit()
    connection.execute("PRAGMA journal_mode=DELETE")
    connection.execute("PRAGMA optimize")
    connection.commit()
    check = connection.execute("PRAGMA integrity_check").fetchone()[0]
    if check != "ok":
        raise RuntimeError(f"SQLite integrity_check failed: {check}")
    connection.close()
    return tokenizer


def build_html_index(path: Path, conversations: list[dict[str, Any]], search_text: dict[str, str], topic_map: dict[str, list[str]]) -> None:
    records = []
    for row in conversations:
        cid = row["conversation_id"]
        records.append({
            "id": cid,
            "title": row["title"],
            "date": row["create_iso"][:10] if row["create_iso"] else "unknown",
            "createdAt": float(row["create_time"]) if row["create_iso"] else None,
            "updatedAt": float(row["update_time"]) if row["update_iso"] else None,
            "model": row["default_model_slug"],
            "messages": row["message_count_all"],
            "canonical": row["message_count_canonical"],
            "topics": topic_map.get(cid, []),
            "href": row["html_path"].replace("html/", "", 1),
            "search": search_text.get(cid, ""),
        })
    payload = json.dumps(records, ensure_ascii=False, separators=(",", ":"))
    payload = payload.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    document = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="referrer" content="no-referrer">
<title>ChatGPT History Archive</title>
<style>
:root{{--ink:#172033;--muted:#667085;--line:#d9deea;--accent:#185abc;--surface:#fff}}*{{box-sizing:border-box}}body{{margin:0;background:#f5f7fb;color:var(--ink);font-family:ui-sans-serif,system-ui,-apple-system,"Segoe UI","Microsoft YaHei",sans-serif}}main{{max-width:1180px;margin:auto;padding:32px 20px}}h1{{margin-bottom:6px}}.lede{{color:var(--muted);margin-top:0}}.search{{position:sticky;top:0;padding:16px 0;background:#f5f7fbee;backdrop-filter:blur(8px)}}input,select{{font:inherit;padding:12px;border:1px solid var(--line);border-radius:10px;background:#fff}}input{{width:min(720px,100%)}}.controls{{display:flex;gap:10px;flex-wrap:wrap}}#status{{color:var(--muted);margin:12px 0}}.item{{display:grid;grid-template-columns:132px minmax(0,1fr) minmax(0,16%);gap:18px;align-items:start;background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:16px;margin:10px 0}}.title{{font-weight:750;color:var(--accent);text-decoration:none}}.meta,.topics{{color:var(--muted);font-size:.9rem}}.badge{{display:inline-block;background:#eef3ff;border-radius:999px;padding:3px 8px;margin:3px 4px 0 0}}@media(max-width:700px){{.item{{grid-template-columns:minmax(0,1fr)}}}}
body{{overflow-wrap:anywhere}}.item>*,input,select{{min-width:0;max-width:100%}}.badge{{max-width:100%}}
.title:hover,.title:focus-visible{{text-decoration:underline}}.title{{scroll-margin-top:135px}}
input{{flex:1 1 280px;width:auto}}.empty{{padding:16px;background:var(--surface);border:1px solid var(--line);border-radius:12px}}
@media(max-width:700px){{main{{padding:12px}}h1{{font-size:1.5rem}}input{{flex-basis:100%}}select{{flex:1 1 120px;padding:10px 6px}}.item{{gap:6px}}.title{{scroll-margin-top:220px}}}}
@media(max-width:390px){{select{{flex-basis:100%}}.search{{position:static}}.title{{scroll-margin-top:10px}}}}
@media(max-height:520px){{.search{{position:static}}.title{{scroll-margin-top:10px}}}}
</style></head><body><main><h1>ChatGPT History Archive</h1><p class="lede">Searches titles, topics, and the full text of all exported message nodes. Open any result to view its current branch and alternate branches.</p>
<section class="search" role="search"><div class="controls"><input id="query" aria-label="Search all conversations" type="search" placeholder="Search / 搜索会话" autocomplete="off" spellcheck="false"><select id="topic" aria-label="Filter by topic"><option value="">All topics</option></select><select id="sort" aria-label="Sort conversations"><option value="updated-desc">Recently updated</option><option value="created-desc">Recently created</option><option value="created-asc">Oldest first</option><option value="title">Title</option></select></div><noscript>Enable JavaScript for offline search or open individual pages in the conversations folder.</noscript><div id="status" role="status" aria-atomic="true"></div></section><section id="results"></section>
<script>const DATA={payload};const q=document.querySelector('#query'),topic=document.querySelector('#topic'),sort=document.querySelector('#sort'),results=document.querySelector('#results'),status=document.querySelector('#status');
const esc=s=>String(s??'').replace(/[&<>\"]/g,c=>({{'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;'}}[c]));
[...new Set(DATA.flatMap(x=>x.topics))].sort().forEach(t=>topic.insertAdjacentHTML('beforeend',`<option>${{esc(t)}}</option>`));
function compareTimes(a,b,direction){{
  if (a == null || b == null) return Number(a == null) - Number(b == null);
  return direction * (a - b);
}}
function render(){{const needle=q.value.trim().normalize('NFC').toLowerCase(),chosen=topic.value;let rows=DATA.filter(x=>(!chosen||x.topics.includes(chosen))&&(!needle||(`${{x.title}}\n${{x.topics.join(' ')}}\n${{x.search}}`).normalize('NFC').toLowerCase().includes(needle)));const mode=sort.value;rows.sort((a,b)=>mode==='created-asc'?compareTimes(a.createdAt,b.createdAt,1):mode==='created-desc'?compareTimes(a.createdAt,b.createdAt,-1):mode==='title'?a.title.localeCompare(b.title):compareTimes(a.updatedAt??a.createdAt,b.updatedAt??b.createdAt,-1));status.textContent=`${{rows.length}} of ${{DATA.length}} conversations`;results.innerHTML=rows.length===0?'<p class="empty">No conversations found. Try another term or select All topics.<br><span lang="zh-CN">未找到会话，请更换关键词或选择全部主题。</span></p>':rows.map(x=>`<article class="item"><div class="meta">${{esc(x.date)}}<br>${{x.messages}} message node${{x.messages===1?'':'s'}}<br>${{x.canonical}} on current branch</div><div><a class="title" href="${{esc(x.href)}}">${{esc(x.title)}}</a><div class="topics">${{x.topics.map(t=>`<span class="badge">${{esc(t)}}</span>`).join('')}}</div></div><div class="meta">${{esc(x.model||'unknown model')}}</div></article>`).join('')}}</script>
<script>q.addEventListener('input',render);topic.addEventListener('change',render);sort.addEventListener('change',render);render();</script></main></body></html>"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(document, encoding="utf-8", newline="\n")


def write_knowledge_candidates(path: Path, candidates: list[dict[str, Any]]) -> None:
    by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in candidates:
        by_type[row["candidate_type"]].append(row)
    lines = [
        "# Automatically extracted knowledge candidates", "",
        "This is a retrieval aid, not a verified personal profile. Candidates come only from user-authored messages, but each item still requires human review. Assistant-authored claims were excluded by design.", "",
    ]
    for kind in ("background", "experience_evidence", "preference", "goal", "constraint", "decision"):
        lines.extend([f"## {kind.replace('_', ' ').title()}", ""])
        rows = sorted(by_type.get(kind, []), key=lambda r: (-r["score"], r["create_iso"]))[:40]
        if not rows:
            lines.extend(["_No candidates._", ""])
            continue
        for row in rows:
            lines.append(f"- [{markdown_label(row['title'])}]({row['source_link']}) — {markdown_label(row['excerpt'])} — `{row['create_iso']}`")
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8", newline="\n")


def main() -> int:
    args = parse_args()
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if os.name == "posix":
        os.umask(0o077)
    source = args.source.resolve()
    output = args.output.resolve()
    try:
        tz = timezone.utc if args.timezone == "UTC" else ZoneInfo(args.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise SystemExit("Unknown time zone or missing tzdata. Use UTC or install a time zone database.") from None
    if not source.is_dir():
        raise SystemExit("Provide the directory containing the unpacked export")
    if args.output.is_symlink() or (output.exists() and (not output.is_dir() or any(output.iterdir()))):
        raise SystemExit("Use a new empty output directory")
    if source == output or source in output.parents or output in source.parents:
        raise SystemExit("Use separate source and output directories")
    project = Path(__file__).resolve().parent
    if any(project == directory or project in directory.parents for directory in (source, output)):
        raise SystemExit("Keep private inputs and results outside the project directory")

    shard_paths = sorted(source.glob("conversations-*.json"))
    single = source / "conversations.json"
    if single.exists() and shard_paths:
        raise SystemExit("Separate single-file and split exports before importing")
    if not shard_paths and single.is_file():
        shard_paths = [single]
    if not shard_paths:
        raise SystemExit("Expected conversations.json or conversations-*.json")
    inputs = shard_paths + list(source.glob("*.dat"))
    name_map = source / "conversation_asset_file_names.json"
    if name_map.exists() or name_map.is_symlink():
        inputs.append(name_map)
    if any(p.is_symlink() or not p.is_file() for p in inputs):
        raise SystemExit("Expected regular export files without symbolic links")
    raw_conversations: list[dict[str, Any]] = []
    shard_counts: dict[str, int] = {}
    ids: set[str] = set()
    message_ids: set[str] = set()
    for order, shard in enumerate(shard_paths, 1):
        before = len(raw_conversations)
        raw_conversations.extend(read_shard(shard, order, ids, message_ids, tz))
        shard_counts[shard.name] = len(raw_conversations) - before
    if not raw_conversations:
        raise SystemExit("Expected at least one conversation in the export")

    output.mkdir(parents=True, exist_ok=True, mode=0o700)
    for sub in ("markdown/conversations", "html/conversations", "csv", "knowledge-base", "reproducibility"):
        (output / sub).mkdir(parents=True, exist_ok=False)

    assets, assets_by_id, assets_by_name_size, assets_by_name = prepare_assets(source, output, args.skip_assets)

    conversation_rows: list[dict[str, Any]] = []
    message_rows: list[dict[str, Any]] = []
    attachment_rows: list[dict[str, Any]] = []
    topic_rows: list[dict[str, Any]] = []
    candidate_rows: list[dict[str, Any]] = []
    attachments_by_message: dict[str, list[dict[str, Any]]] = defaultdict(list)
    search_text_by_conversation: dict[str, str] = {}
    topics_by_conversation: dict[str, list[str]] = defaultdict(list)
    missing_message_nodes = 0
    invalid_parent_refs = 0
    role_counts: Counter[str] = Counter()
    content_type_counts: Counter[str] = Counter()
    model_counts: Counter[str] = Counter()

    ordered_conversations = sorted(raw_conversations, key=lambda c: (float(c.get("create_time") or 0), str(c.get("id") or "")))
    for conversation in ordered_conversations:
        cid = str(conversation.get("id") or conversation.get("conversation_id") or "")
        title = str(conversation.get("title") or "Untitled conversation")
        mapping = conversation.get("mapping") or {}
        canonical_ids = canonical_node_ids(conversation)
        create_iso = timestamp_iso(conversation.get("create_time"), tz)
        update_iso = timestamp_iso(conversation.get("update_time"), tz)
        date = timestamp_date(conversation.get("create_time"), tz)
        year, month = (date.split("-")[:2] if date != "unknown-date" else ["unknown", "unknown"])
        file_base = f"{date}__{slug(title)}__{hashlib.sha256(cid.encode()).hexdigest()[:20]}"
        md_rel = Path("markdown") / "conversations" / year / month / f"{file_base}.md"
        html_rel = Path("html") / "conversations" / f"{file_base}.html"

        local_rows: list[dict[str, Any]] = []
        conversation_topic_counter: Counter[str] = Counter()
        for node_id, node_value in mapping.items():
            node = node_value or {}
            message = node.get("message")
            if not message:
                missing_message_nodes += 1
                continue
            parent_id = node.get("parent")
            if parent_id and parent_id not in mapping:
                invalid_parent_refs += 1
            author = message.get("author") or {}
            role = str(author.get("role") or "unknown")
            content = message.get("content") or {}
            content_type = str(content.get("content_type") or "unknown")
            text = message_text(message)
            metadata = message.get("metadata") or {}
            model = str(metadata.get("model_slug") or "")
            row = {
                "message_id": str(message.get("id") or node_id),
                "conversation_id": cid,
                "parent_id": str(parent_id or ""),
                "child_ids_json": json.dumps(node.get("children") or [], ensure_ascii=False, separators=(",", ":")),
                "role": role,
                "author_name": str(author.get("name") or ""),
                "create_time": message.get("create_time"),
                "create_iso": timestamp_iso(message.get("create_time"), tz),
                "update_time": message.get("update_time"),
                "update_iso": timestamp_iso(message.get("update_time"), tz),
                "content_type": content_type,
                "text": text,
                "model_slug": model,
                "is_canonical": 1 if node_id in canonical_ids else 0,
                "depth": node_depth(node_id, mapping),
                "content_json": json.dumps(content, ensure_ascii=False, separators=(",", ":")),
                "metadata_json": json.dumps(metadata, ensure_ascii=False, separators=(",", ":")),
            }
            local_rows.append(row)
            role_counts[role] += 1
            content_type_counts[content_type] += 1
            if model:
                model_counts[model] += 1
            if role == "user" and text:
                conversation_topic_counter.update(topic_scores(text))
                for kind, score in candidate_scores(text).items():
                    candidate_rows.append({
                        "candidate_type": kind,
                        "score": score,
                        "conversation_id": cid,
                        "message_id": row["message_id"],
                        "create_iso": row["create_iso"],
                        "title": title,
                        "excerpt": excerpt(text),
                        "text": text,
                        "source_link": "",
                    })
            attachments = metadata.get("attachments") or []
            if isinstance(attachments, list):
                for index, attachment in enumerate(attachments):
                    if not isinstance(attachment, dict):
                        attachment = {"name": scalar_text(attachment)}
                    matched, method, status = match_attachment(attachment, assets_by_id, assets_by_name_size, assets_by_name)
                    if matched:
                        matched.referenced_count += 1
                    attachment_row = {
                        "attachment_row_id": f"{cid}:{row['message_id']}:{index}",
                        "conversation_id": cid,
                        "message_id": row["message_id"],
                        "attachment_id": str(attachment.get("id") or ""),
                        "name": str(attachment.get("name") or ""),
                        "mime_type": str(attachment.get("mime_type") or ""),
                        "size_bytes": attachment.get("size"),
                        "asset_id": matched.asset_id if matched else "",
                        "asset_relative_path": matched.relative_path if matched and not args.skip_assets else "",
                        "match_status": status,
                        "match_method": method,
                        "raw_json": json.dumps(attachment, ensure_ascii=False, separators=(",", ":")),
                    }
                    attachment_rows.append(attachment_row)
                    attachments_by_message[row["message_id"]].append(attachment_row)

        local_rows.sort(key=lambda r: (float(r["create_time"] or 0), r["depth"], r["message_id"]))
        message_rows.extend(local_rows)
        canonical_count = sum(row["is_canonical"] for row in local_rows)
        conversation_row = {
            "conversation_id": cid,
            "title": title,
            "create_time": conversation.get("create_time"),
            "create_iso": create_iso,
            "update_time": conversation.get("update_time"),
            "update_iso": update_iso,
            "default_model_slug": str(conversation.get("default_model_slug") or ""),
            "is_archived": int(bool(conversation.get("is_archived"))),
            "is_starred": int(bool(conversation.get("is_starred"))),
            "is_read_only": int(bool(conversation.get("is_read_only"))),
            "current_node": str(conversation.get("current_node") or ""),
            "message_count_all": len(local_rows),
            "message_count_canonical": canonical_count,
            "user_message_count": sum(1 for row in local_rows if row["role"] == "user"),
            "assistant_message_count": sum(1 for row in local_rows if row["role"] == "assistant"),
            "markdown_path": md_rel.as_posix(),
            "html_path": html_rel.as_posix(),
        }
        conversation_rows.append(conversation_row)
        conversation["_create_iso"] = create_iso
        conversation["_update_iso"] = update_iso
        for topic, score in sorted(conversation_topic_counter.items(), key=lambda item: (-item[1], item[0])):
            topic_rows.append({"conversation_id": cid, "topic": topic, "score": score})
            topics_by_conversation[cid].append(topic)
        search_text_by_conversation[cid] = "\n".join(row["text"] for row in local_rows if row["text"])
        build_markdown(conversation, local_rows, attachments_by_message, output / md_rel, output)
        build_conversation_html(conversation, local_rows, attachments_by_message, output / html_rel, output)

    md_lookup = {row["conversation_id"]: row["markdown_path"] for row in conversation_rows}
    for candidate in candidate_rows:
        md_path = output / md_lookup[candidate["conversation_id"]]
        kb_path = output / "knowledge-base" / "AUTO_CANDIDATES.md"
        rel = os.path.relpath(md_path, kb_path.parent).replace(os.sep, "/")
        candidate["source_link"] = rel + "#msg-" + quote(candidate["message_id"], safe="")

    build_meta = {
        "built_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_directory": "local export",
        "timezone": args.timezone,
        "conversation_shards": shard_counts,
        "skip_assets": args.skip_assets,
    }
    database_path = output / "chatgpt_history.sqlite"
    fts_tokenizer = create_database(database_path, conversation_rows, message_rows, attachment_rows, assets, topic_rows, candidate_rows, build_meta)
    build_meta["fts_tokenizer"] = fts_tokenizer

    conversation_fields = list(conversation_rows[0].keys()) if conversation_rows else []
    message_fields = [
        "message_id", "conversation_id", "parent_id", "child_ids_json", "role", "author_name",
        "create_time", "create_iso", "update_time", "update_iso", "content_type", "text",
        "model_slug", "is_canonical", "depth", "content_json", "metadata_json",
    ]
    attachment_fields = [
        "attachment_row_id", "conversation_id", "message_id", "attachment_id", "name", "mime_type",
        "size_bytes", "asset_id", "asset_relative_path", "match_status", "match_method", "raw_json",
    ]
    write_csv(output / "csv" / "conversations.csv", conversation_fields, conversation_rows)
    write_csv(output / "csv" / "messages.csv", message_fields, message_rows)
    write_csv(output / "csv" / "attachments.csv", attachment_fields, attachment_rows)
    asset_rows = [a.__dict__ for a in assets]
    write_csv(output / "csv" / "assets.csv", list(asset_rows[0].keys()) if asset_rows else ["asset_id"], asset_rows)
    write_csv(output / "csv" / "conversation_topics.csv", ["conversation_id", "topic", "score"], topic_rows)
    write_csv(output / "csv" / "knowledge_candidates.csv", ["candidate_type", "score", "conversation_id", "message_id", "create_iso", "title", "excerpt", "text", "source_link"], candidate_rows)
    write_csv(output / "csv" / "model_counts.csv", ["model_slug", "message_count"], ({"model_slug": key, "message_count": value} for key, value in model_counts.most_common()))

    build_html_index(output / "html" / "index.html", conversation_rows, search_text_by_conversation, topics_by_conversation)
    write_knowledge_candidates(output / "knowledge-base" / "AUTO_CANDIDATES.md", candidate_rows)

    attachment_status = Counter(row["match_status"] for row in attachment_rows)
    attachment_methods = Counter(row["match_method"] for row in attachment_rows)
    orphan_assets = sum(1 for asset in assets if asset.referenced_count == 0)
    missing_timestamps = sum(1 for row in message_rows if not row["create_iso"])
    noncanonical = sum(1 for row in message_rows if not row["is_canonical"])
    date_values = [row["create_iso"] for row in message_rows if row["create_iso"]]
    quality = {
        "conversation_count": len(conversation_rows),
        "conversation_unique_id_count": len({row["conversation_id"] for row in conversation_rows}),
        "conversation_duplicate_ids": [],  # Duplicate IDs are rejected before any output is written.
        "message_node_count": len(message_rows),
        "canonical_message_count": sum(row["is_canonical"] for row in message_rows),
        "alternate_message_count": noncanonical,
        "null_message_node_count": missing_message_nodes,
        "invalid_parent_reference_count": invalid_parent_refs,
        "message_missing_timestamp_count": missing_timestamps,
        "message_date_min": min(date_values) if date_values else "",
        "message_date_max": max(date_values) if date_values else "",
        "roles": dict(role_counts),
        "content_types": dict(content_type_counts),
        "asset_file_count": len(assets),
        "asset_total_bytes": sum(asset.size_bytes for asset in assets),
        "orphan_asset_count_by_message_metadata": orphan_assets,
        "attachment_reference_count": len(attachment_rows),
        "attachment_match_status": dict(attachment_status),
        "attachment_match_methods": dict(attachment_methods),
        "fts_tokenizer": fts_tokenizer,
        "sqlite_integrity_check": "ok",
    }
    json_dump(output / "BUILD_INFO.json", {**build_meta, "quality": quality})

    quality_lines = [
        "# Data-quality report", "",
        "## Dataset and grain", "",
        f"- Source: local export (read-only)",
        f"- Conversation shards: {len(shard_paths)}; conversations: {len(conversation_rows)}; unique IDs: {quality['conversation_unique_id_count']}",
        f"- Message grain: one row per exported message node. Messages: {len(message_rows)}; current-branch: {quality['canonical_message_count']}; alternate-branch: {noncanonical}",
        f"- Date span: {quality['message_date_min']} to {quality['message_date_max']} ({args.timezone})", "",
        "## Checks performed", "",
        "- Parsed every conversation shard and rejected duplicate conversation IDs.",
        "- Checked parent references, missing message payloads, timestamps, roles, and content types.",
        "- Preserved raw `content` and `metadata` JSON in SQLite. CSV previews guard formula-like values.",
        "- Matched assets by ID or unique name with available size checks. Size alone is insufficient.",
        "- Ran SQLite `PRAGMA integrity_check` and created an FTS5 search index.", "",
        "## Findings", "",
        "- Duplicate conversation IDs: 0.",
        f"- Null-message structural nodes: {missing_message_nodes}. These are expected root placeholders and are not message loss.",
        f"- Invalid parent references: {invalid_parent_refs}.",
        f"- Messages without usable timestamps: {missing_timestamps}.",
        f"- Exported assets: {len(assets)} ({quality['asset_total_bytes'] / 1024 / 1024:.2f} MiB).",
        f"- Attachment references: {len(attachment_rows)}; matched: {attachment_status.get('matched', 0)}; ambiguous: {attachment_status.get('ambiguous', 0)}; missing: {attachment_status.get('missing', 0)}.",
        f"- Assets not linked through message attachment metadata: {orphan_assets}. Metadata is indexed, and binaries are copied only when enabled.",
        f"- SQLite integrity: ok; FTS tokenizer: `{fts_tokenizer}`.", "",
        "## Interpretation and limitations", "",
        "- A missing attachment match means the referenced binary was not deterministically identifiable among the exported assets; the reference and raw metadata are still preserved.",
        "- The current branch follows each conversation's `current_node` parent chain. All other message nodes are retained as alternate branches.",
        "- Topic labels and knowledge candidates are deterministic retrieval aids. They are not verified biographical facts.",
        "- The curated personal knowledge base must cite user-authored source messages and label inference or unresolved conflicts explicitly.", "",
    ]
    (output / "DATA_QUALITY.md").write_text("\n".join(quality_lines), encoding="utf-8", newline="\n")

    sql_examples = """-- Open with sqlite3 chatgpt_history.sqlite
-- Trigram FTS supports substring-style searches when the build reports tokenizer=trigram.
SELECT c.create_iso, c.title, m.role, snippet(messages_fts, 4, '[', ']', ' … ', 20) AS hit
FROM messages_fts
JOIN messages m ON m.message_id = messages_fts.message_id
JOIN conversations c ON c.conversation_id = m.conversation_id
WHERE messages_fts MATCH 'project'
ORDER BY m.create_time;

-- Exact text fallback that works regardless of FTS tokenizer (slower):
SELECT c.create_iso, c.title, m.role, substr(m.text, 1, 500) AS text
FROM messages m JOIN conversations c USING (conversation_id)
WHERE instr(lower(m.text), lower('meeting')) > 0
ORDER BY m.create_time;

-- Only user-authored current-branch messages:
SELECT c.title, m.create_iso, m.text
FROM messages m JOIN conversations c USING (conversation_id)
WHERE m.role='user' AND m.is_canonical=1
ORDER BY m.create_time;
"""
    (output / "reproducibility" / "search_examples.sql").write_text(sql_examples, encoding="utf-8", newline="\n")

    readme = f"""# ChatGPT history archive

Built from a read-only ChatGPT web export on {build_meta['built_at_utc']}.

## Start here

- Open `html/index.html` in a browser for offline full-text search and conversation browsing.
- Use `chatgpt_history.sqlite` for structured and full-text queries.
- Browse `markdown/conversations/` for durable plain-text transcripts.
- Use `csv/` for previews. Formula-like text has an added apostrophe. Use SQLite for original values.
- Read `knowledge-base/` for generated candidates requiring manual review.
- Read `DATA_QUALITY.md` before relying on attachment coverage or automated topic labels.

## Data model

- `conversations`: one row per exported conversation.
- `messages`: one row per exported message node, including alternate branches.
- `is_canonical=1`: the node lies on the conversation's current branch.
- `attachments`: message attachment metadata plus deterministic asset-match status.
- `assets`: metadata and hashes of exported `.dat` files. Paths are blank when asset copying was skipped.
- `messages_fts`: FTS5 search over title, role, and message text using `{fts_tokenizer}` tokenization.
- `knowledge_candidates`: user-message-only retrieval candidates; not automatically verified facts.

## Privacy

This archive contains the same sensitive personal content as the source export, plus a searchable index. Keep the folder private. The build did not modify the source export.
"""
    (output / "README.md").write_text(readme, encoding="utf-8", newline="\n")

    script_target = output / "reproducibility" / Path(__file__).name
    shutil.copyfile(Path(__file__).resolve(), script_target)

    checksum_paths = [
        p for p in output.rglob("*")
        if p.is_file() and p.name != "checksums.sha256"
    ]
    with (output / "checksums.sha256").open("w", encoding="utf-8", newline="\n") as handle:
        for path in sorted(checksum_paths, key=lambda p: p.relative_to(output).as_posix()):
            handle.write(f"{sha256_file(path)}  {path.relative_to(output).as_posix()}\n")

    print(json.dumps({
        "output": "archive created",
        "conversations": len(conversation_rows),
        "messages": len(message_rows),
        "canonical_messages": quality["canonical_message_count"],
        "alternate_messages": noncanonical,
        "assets": len(assets),
        "attachments": dict(attachment_status),
        "fts_tokenizer": fts_tokenizer,
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except sqlite3.Error:
        raise SystemExit("Cannot build the database. Check SQLite FTS5 support and disk space.") from None
    except OSError:
        raise SystemExit("Cannot read or write archive files. Check permissions, path lengths and disk space.") from None
    except Exception:
        raise SystemExit("Archive build failed. Check the export format and run check.py.") from None
