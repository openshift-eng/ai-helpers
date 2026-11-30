"""Convert the Markdown subset used in triage analyses to Atlassian Document Format."""

import re

INLINE_RE = re.compile(r"`([^`]+)`|\*\*([^*]+)\*\*|\[([^\]]+)\]\((https?://[^)\s]+)\)")
LIST_RE = re.compile(r"^\s*([-*]|\d+[.)])\s+(.*)$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
FENCE_RE = re.compile(r"^```\s*([A-Za-z0-9_+-]*)(?:\s+[^`]*)?\s*$")
FENCE_CLOSE_RE = re.compile(r"^```\s*$")


def text(value, marks=None):
    node = {"type": "text", "text": value}
    if marks:
        node["marks"] = marks
    return node


def inline(value):
    nodes, pos = [], 0
    for m in INLINE_RE.finditer(value):
        if m.start() > pos:
            nodes.append(text(value[pos:m.start()]))
        if m.group(1):
            nodes.append(text(m.group(1), [{"type": "code"}]))
        elif m.group(2):
            nodes.append(text(m.group(2), [{"type": "strong"}]))
        else:
            nodes.append(text(m.group(3), [{"type": "link", "attrs": {"href": m.group(4)}}]))
        pos = m.end()
    if pos < len(value):
        nodes.append(text(value[pos:]))
    return nodes


def paragraph(value):
    return {"type": "paragraph", "content": inline(value)}


def convert(markdown):
    """List of ADF block nodes."""
    blocks, lines, i = [], markdown.splitlines(), 0
    while i < len(lines):
        line = lines[i]
        fence = FENCE_RE.match(line)
        if fence:
            body, i = [], i + 1
            while i < len(lines) and not FENCE_CLOSE_RE.match(lines[i]):
                body.append(lines[i])
                i += 1
            i += 1
            joined = "\n".join(body)
            block = {"type": "codeBlock", "content": [text(joined)] if joined else []}
            if fence.group(1):
                block["attrs"] = {"language": fence.group(1)}
            blocks.append(block)
            continue
        heading = HEADING_RE.match(line)
        if heading:
            blocks.append({"type": "heading", "attrs": {"level": len(heading.group(1))},
                           "content": inline(heading.group(2).strip())})
            i += 1
            continue
        if re.match(r"^\s*(---+|\*\*\*+)\s*$", line):
            blocks.append({"type": "rule"})
            i += 1
            continue
        item = LIST_RE.match(line)
        if item:
            ordered = item.group(1) not in "-*"
            start = int(item.group(1)[:-1]) if ordered else None
            items = []
            while i < len(lines):
                item = LIST_RE.match(lines[i])
                if item:
                    if (item.group(1) not in "-*") != ordered:
                        break
                    items.append(item.group(2))
                elif lines[i].strip() and lines[i][:1] in " \t" and items:
                    items[-1] += " " + lines[i].strip()
                else:
                    break
                i += 1
            block = {"type": "orderedList" if ordered else "bulletList", "content": [
                {"type": "listItem", "content": [paragraph(v)]} for v in items]}
            if ordered:
                block["attrs"] = {"order": start}
            blocks.append(block)
            continue
        if not line.strip():
            i += 1
            continue
        para = []
        while i < len(lines) and lines[i].strip() and not (
                FENCE_RE.match(lines[i]) or HEADING_RE.match(lines[i]) or LIST_RE.match(lines[i])):
            para.append(lines[i].strip())
            i += 1
        blocks.append(paragraph(" ".join(para)))
    return blocks
