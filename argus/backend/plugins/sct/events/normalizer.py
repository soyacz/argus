"""Turn an SCT event message into the fingerprint and the text of its duplicate check.

The message is parsed once into the event class, the subtype, the body and the frames
of its trace. The fingerprint is a hash of the class, the subtype and the frame names,
so two events with distinct backtraces never share one. The text is the input of the
embedding model: the class, the subtype, the scrubbed body and the frame names.
"""

import hashlib
import re
from dataclasses import dataclass

BODY_LENGTH = 500
COREDUMP_CLASS = "CoreDumpEvent"

_HEADER = re.compile(r"^\((\w+) Severity\.\w+\)")
_SUBTYPE = re.compile(r"\btype=(\w+)")
_SIGNAL = re.compile(r"\bSignal: \d+ \((\w+)\)")
_FIELDS = re.compile(
    r"\bregex=.*?(?= line_number=|$)"
    r"|\b(?:period_type|event_id|line_number|build_id|duration|type|node|target_node)=\S+"
    r"|\(BuildId: \w+\)",
    re.MULTILINE,
)
_BACKTRACE_START = re.compile(r"^(?:Backtrace:|\[Backtrace #\d+\])\s*$")
_CPP_FRAME = re.compile(r"^(?: \(inlined by\) )?(?P<function>.+) at \S+$")
_CORE_FRAME = re.compile(r"^\s*#\d+\s+0x[0-9a-fA-F]+\s+(?P<function>\S+)")
_CORE_THREAD = re.compile(r"^\s*Stack trace of thread")
_PYTHON_FRAME = re.compile(r'^\s*File "(?P<file>[^"]+)", line \d+, in (?P<function>\S+)')
_PYTHON_SOURCE = "    "
_WORDS = re.compile(r"[^A-Za-z0-9]+")

# One pass: the engine consumes each character once, so no alternative reads the output
# of another. The order of the alternatives is the only precedence.
_SCRUB = re.compile(
    r"""
    (?P<ID>\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b)
  | (?P<TS>\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)
  | (?P<NODE>(?:Node\s+)?\b[\w-]+-(?:db|loader|monitor)-node-[\w-]*\d\b(?:\s*\[[^\]]*\])?)
  | (?P<IP>\b(?:\d{1,3}\.){3}\d{1,3}\b|\b(?:[0-9a-fA-F]{1,4}:){2,7}[0-9a-fA-F]{1,4}\b)
  | (?P<ADDR>(?:/\S+\.so(?:\.\d+)*\+)?\b0x[0-9a-fA-F]+\b)
  | (?P<PROC>\bscylla\[\d+\]:?)
  | (?P<SHARD>\[shard\s*\d+[^\]]*\]|\bshard\s+\d+\b)
  | (?P<PATH>(?<![\w.])/(?:[\w.@+-]+/)+[\w.@+-]*)
  | (?P<HEX>\b(?=[0-9a-f]*\d)(?=\d*[a-f])[0-9a-f]{12,}\b)
  | (?P<NUM>\b\d+(?:\.\d+)*\b)
    """,
    re.VERBOSE,
)
_DROPPED = frozenset({"ADDR", "PROC", "TS"})

# Frames that say nothing about the failure: a frame without a symbol, trace capture,
# scheduler loop, thread start, signal raise and the standard library. Without them one failure has one fingerprint on
# every node and every shard.
_SKIP_PREFIXES = (
    "seastar::backtrace",
    "seastar::current_backtrace",
    "seastar::current_tasktrace",
    "seastar::print_with_backtrace",
    "seastar::backtrace_buffer",
    "seastar::internal::cpu_stall_detector",
    "seastar::memory::cpu_pages::warn_large_allocation",
    "seastar::memory::allocate_slowpath",
    "seastar::reactor::",
    "seastar::smp::",
    "seastar::app_template::",
    "seastar::posix_thread::",
    "std::",
    "__libc_start",
)
_SKIP_NAMES = frozenset({
    "??",
    "n/a",
    "start_thread",
    "thread_start",
    "clone",
    "clone3",
    "__clone",
    "__clone3",
    "__GI___clone",
    "__GI___clone3",
    "main",
    "scylla_main",
    "_start",
    "__pthread_kill_implementation",
    "raise",
})


@dataclass(frozen=True, slots=True)
class NormalizedEvent:
    fingerprint: str  # SHA-1 hex of the class, the subtype and the frame names
    text: str  # the input of the embedding model
    always_original: bool  # a coredump event without a stack: a distinct core with no crash data


@dataclass(frozen=True, slots=True)
class _Parsed:
    event_class: str
    subtype: str
    body: str
    frames: tuple[str, ...]
    core_stack: bool


def normalize(message: str) -> NormalizedEvent:
    parsed = _parse(message)
    fingerprint = hashlib.sha1("\n".join((parsed.event_class, parsed.subtype, *parsed.frames)).encode()).hexdigest()
    return NormalizedEvent(
        fingerprint=fingerprint,
        text=_text(parsed, message),
        always_original=parsed.event_class == COREDUMP_CLASS and not parsed.frames,
    )


def scrub(text: str) -> str:
    return " ".join(_SCRUB.sub(_replacement, text).split())


def _replacement(match: re.Match) -> str:
    kind = match.lastgroup
    if kind in _DROPPED:
        return ""
    if kind == "PATH":
        return match.group(0).rstrip("/").rsplit("/", 1)[-1]
    return kind or ""


def _parse(message: str) -> _Parsed:
    lines = message.splitlines() if "\n" in message else message.split("\\n")
    header = _HEADER.match(message)
    subtype = _SUBTYPE.search(lines[0]) if lines else None
    body: list[str] = []
    frames: list[str] = []
    in_backtrace = core_stack = core_done = False
    for line in lines:
        if _BACKTRACE_START.match(line):
            in_backtrace = True
        elif match := _PYTHON_FRAME.match(line):
            frames.append(f"{match.group('file').rsplit('/', 1)[-1]}:{match.group('function')}")
        elif match := _CORE_FRAME.match(line):
            core_stack = True
            if not core_done:
                frames.append(match.group("function"))
        elif _CORE_THREAD.match(line):
            core_done = core_stack
        elif in_backtrace and (match := _CPP_FRAME.match(line)):
            frames.append(_function_name(match.group("function")))
        elif not in_backtrace and not (frames and line.startswith(_PYTHON_SOURCE)):
            body.append(line)
    text = "\n".join(body)
    if header:
        text = text[header.end() :]
    return _Parsed(
        event_class=header.group(1) if header else "",
        subtype=subtype.group(1) if subtype else "",
        body=scrub(_FIELDS.sub("", text)),
        frames=tuple(frame for frame in frames if frame and not _skipped(frame)),
        core_stack=core_stack,
    )


def _skipped(frame: str) -> bool:
    return frame in _SKIP_NAMES or frame.startswith(_SKIP_PREFIXES)


def _function_name(signature: str) -> str:
    """The qualified function name, without template arguments, call arguments and return type."""
    kept, depth = [], 0
    for char in signature:
        if char in "<(":
            depth += 1
        elif char in ">)":
            depth = max(0, depth - 1)
        elif depth == 0:
            kept.append(char)
    words = "".join(kept).split()
    return next((word for word in reversed(words) if "::" in word), words[-1] if words else "")


def _text(parsed: _Parsed, message: str) -> str:
    if parsed.core_stack and parsed.frames:
        signal = _SIGNAL.search(message)
        detail = f"signal={signal.group(1)}" if signal else ""
    else:
        detail = parsed.body[:BODY_LENGTH]
    shown: list[str] = []
    for frame in parsed.frames:
        words = " ".join(_WORDS.sub(" ", frame).split())
        if not shown or shown[-1] != words:
            shown.append(words)
    head = " ".join(part for part in (parsed.event_class, parsed.subtype, detail) if part)
    return " | ".join(part for part in (head, *shown) if part)
