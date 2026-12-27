"""Single parser for all v2 citation checks. No discovery of arbitrary assets."""
import re

LINK = re.compile(r"(?<![\w./:@%-])https://(?:www\.)?(?:x\.com|twitter\.com)/"
                  r"([a-z0-9_]{1,15})/status/([0-9]{1,20})(?=$|[\s?&#)\]>,;:\"'。；：，、！”」』】）]|[.](?!\w))", re.I)
STATUS = re.compile(r"(?:https?://[^\s)\]>\"'`]+|(?:www\.)?(?:x|twitter)\.com/[^\s)\]>\"'`]*)/status(?:es)?(?:/|\b)", re.I)


def strict_links(text, rows):
    links = list(LINK.finditer(text))
    if len(links) != len(STATUS.findall(text)) or re.search(r"(?i)%2fstatus|/status%2f", text):
        raise ValueError("noncanonical status link")
    ids = {r["id"] for r in rows}
    pairs = [(m[1].lower(), m[2]) for m in links]
    if any(handle == "i" or tid not in ids for handle, tid in pairs):
        raise ValueError("anonymous or unverified link")
    return pairs


def strict_authors(pairs, rows):
    handles, users = {}, {}
    for row in rows:
        handle = row["username"].lower()
        if (not handle or handle == "i" or users.setdefault(row["author_id"], handle) != handle
                or handles.setdefault(row["id"], handle) != handle):
            raise ValueError("conflicting author")
    if any(handles.get(tid) != handle for handle, tid in pairs):
        raise ValueError("unverified citation author")
    return dict(total_status_links=len(pairs), unique_status_ids=len({tid for _, tid in pairs}))
