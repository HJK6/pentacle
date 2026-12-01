"""Read linked work records for quarantine decisions."""
from __future__ import annotations

import re


def item(root, item_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", item_id):
        raise ValueError("invalid work item ID")
    matches = list(root.glob("*/" + item_id + "/summary.md"))
    if len(matches) != 1:
        raise ValueError("missing or ambiguous lifecycle record: " + item_id)
    path = matches[0]
    # Read only scalar frontmatter fields used by the existing lifecycle.
    source = str(path)
    body = path.read_text()
    parts = body.split("---", 2)
    if parts[0] or len(parts) < 3:
        raise ValueError("invalid work frontmatter: " + item_id)
    fields = dict(re.findall(r"^(id|status|owner|updated_at):[ \t]*([^\n]+)$", parts[1], re.M))
    status = path.parent.parent.name
    if (fields.get("status") != status or fields.get("id") != "work_" + item_id
            or not fields.get("owner") or not fields.get("updated_at")):
        raise ValueError("inconsistent lifecycle record: " + item_id)
    return dict(item=item_id, status=status, owner=fields["owner"].strip("'\""), source=source,
                updated=fields["updated_at"].strip("'\""))
