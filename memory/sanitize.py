"""Secret detection, text redaction, and skill-reusability leak checks."""

import re
from typing import Any

REDACTED = "[REDACTED]"

SECRET_KEY = (
    r"(?:[a-z0-9]+_)*(?:api[_-]?key|secret[_-]?(?:access[_-]?)?key|client[_-]?secret|password|passwd|"
    r"(?:(?:access|auth|bearer|private|refresh|session)[_-]?)?token)"
)
KEY_PATTERN = re.compile(SECRET_KEY, re.I)

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")),
    ("private_key_header", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("openai_or_anthropic_key", re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("memory_token", re.compile(r"\bmem_[A-Za-z0-9_-]{24,}\b")),
    # A bare "Bearer <token>" needs a digit in it, so prose such as "Bearer authentication" passes.
    ("bearer_header", re.compile(
        r"(?i)\bAuthorization\s*:\s*Bearer\s+[A-Za-z0-9._~+/=-]{12,}|\bBearer\s+(?=[A-Za-z0-9._~+/=-]*\d)[A-Za-z0-9._~+/=-]{16,}")),
    ("db_credentials", re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^/\s:@]+:[^/\s@]+@")),
    ("jwt_token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}")),
    ("google_key", re.compile(r"\bAIza[A-Za-z0-9_-]{32,}")),
    ("stripe_key", re.compile(r"\bsk_live_[A-Za-z0-9]{16,}")),
    ("kv_secret", re.compile(r"\b" + SECRET_KEY +
        # Six characters or more: "token: None", "password: str" and "token = 4096" are not secrets.
        r"""["']?\s*[:=]\s*(?:"(?:\\.|[^"\\]){6,}"|'(?:\\.|[^'\\]){6,}'|[^\s,;}"'<>]{6,})""", re.I)),
)

HARDCODING_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "windows_user_path",
        re.compile(r"[A-Za-z]:\\Users\\[^\s`\"'<>|]+"),
        "包含本机 Windows 用户绝对路径，建议改为占位符或相对路径以保证跨人复用",
    ),
    (
        "unix_user_path",
        re.compile(r"(?:/Users/|/home/)[A-Za-z0-9._-]+/[^\s`\"'<>|]+"),
        "包含个人主目录绝对路径，建议改为相对路径或变量",
    ),
    (
        "private_lan_ip",
        re.compile(r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3})\b"),
        "包含内网固定 IP，确认是否为团队约定公共地址，否则建议抽为环境变量",
    ),
    (
        "concrete_run_or_task_id",
        re.compile(r"\b(?:MR-\d+|DG-\d+)\b"),
        "正文出现具体运行号或工作项号（MR-*/DG-*），确认是否仅作示例而非把单次任务写死在技能里",
    ),
)


def find_secrets(text: str) -> list[str]:
    """Return unique secret rule names matched in text."""
    if not text:
        return []
    hits: list[str] = []
    for name, pattern in SECRET_PATTERNS:
        if pattern.search(text):
            hits.append(name)
    return hits


def find_secrets_in_payload(value: Any) -> list[str]:
    """Recursively scan nested dicts/lists/strings for secret matches."""
    hits: list[str] = []
    seen: set[str] = set()

    def walk(node: Any) -> None:
        if isinstance(node, str):
            for hit in find_secrets(node):
                if hit not in seen:
                    seen.add(hit)
                    hits.append(hit)
        elif isinstance(node, dict):
            for key, item in node.items():
                if KEY_PATTERN.fullmatch(str(key)) and item and "kv_secret" not in seen:
                    hits.append("kv_secret")
                    seen.add("kv_secret")
                walk(str(key))
                walk(item)
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item)

    walk(value)
    return hits


def redact_text(text: str) -> tuple[str, int]:
    """Replace sensitive patterns in text and return (redacted_text, replacement_count)."""
    if not text:
        return text, 0
    total = 0
    current = text
    for _, pattern in SECRET_PATTERNS:
        current, count = pattern.subn(REDACTED, current)
        total += count
    return current, total


def redact_payload(value: Any) -> tuple[Any, int]:
    """Recursively redact sensitive strings inside JSON-serializable structures."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, list):
        items = []
        total = 0
        for item in value:
            clean, count = redact_payload(item)
            items.append(clean)
            total += count
        return items, total
    if isinstance(value, dict):
        result = {}
        total = 0
        for key, item in value.items():
            clean_key, key_count = redact_text(str(key))
            if KEY_PATTERN.fullmatch(str(key)) and item:
                clean, count = REDACTED, 1
            else:
                clean, count = redact_payload(item)
            result[clean_key] = clean
            total += count + key_count
        return result, total
    return value, 0


def find_hardcoding_warnings(text: str) -> list[str]:
    """Detect user-specific paths or single-run literals that hurt SKILL reusability."""
    if not text:
        return []
    warnings: list[str] = []
    for _, pattern, message in HARDCODING_PATTERNS:
        match = pattern.search(text)
        if match:
            warnings.append(f"{message}（命中：{match.group(0)[:60]}）")
    return warnings
