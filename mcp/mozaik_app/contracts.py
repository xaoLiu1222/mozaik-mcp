"""Tool result, error and annotation helpers."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations


class AppError(RuntimeError):
    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "details": self.details}


class ActionRequiredError(AppError):
    def __init__(self, message: str, dialog: dict, *, image_path: str | None = None, controls: list | None = None):
        super().__init__("action_required", message, {"dialog": dialog, "controls": controls or [], "screenshotPath": image_path})
        self.dialog = dialog
        self.image_path = image_path
        self.controls = controls or []


def ann(*, read_only: bool = False, destructive: bool = False, idempotent: bool = False, open_world: bool = False) -> ToolAnnotations:
    return ToolAnnotations(
        readOnlyHint=bool(read_only),
        destructiveHint=False if read_only else bool(destructive),
        idempotentHint=bool(idempotent),
        openWorldHint=bool(open_world),
    )


def _json_text(data: Any, limit: int = 16000) -> str:
    try:
        text = json.dumps(data, ensure_ascii=False, indent=2, default=str)
    except Exception:
        text = str(data)
    if len(text) > limit:
        return text[:limit] + "\n... (truncated; see structuredContent)"
    return text


def success(data: Any, *, extra_text: str | None = None) -> CallToolResult:
    if not isinstance(data, dict):
        data = {"result": data}
    text = _json_text(data)
    if extra_text:
        text = extra_text + "\n" + text
    return CallToolResult(content=[TextContent(type="text", text=text)], structuredContent=data, isError=False)


def success_with_image(data: dict, image_path: str | Path, *, mime_type: str = "image/png") -> CallToolResult:
    raw = Path(image_path).read_bytes()
    data = dict(data)
    data.pop("imagePath", None)
    content = [
        TextContent(type="text", text=_json_text(data)),
        ImageContent(type="image", data=base64.b64encode(raw).decode("ascii"), mimeType=mime_type),
    ]
    return CallToolResult(content=content, structuredContent=data, isError=False)


def error(code: str, message: str, details: dict | None = None) -> CallToolResult:
    payload = {"error": {"code": code, "message": message, "details": details or {}}}
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, indent=2, default=str))],
        structuredContent=payload,
        isError=True,
    )
