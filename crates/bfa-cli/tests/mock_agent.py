"""Scripted stand-in for an external agent (`bfa go --agent ...`).

BFA runs it in the attempt's workspace with BRIEF.md on stdin. The first
round makes a plausible but wrong edit to catalog.unique_tags (dict.fromkeys
cannot hold unhashable items, so the project's tests fail); once the brief
carries feedback from that verification it makes a correct edit. Each brief
is saved to the state directory given as the first argument so the test can
check what the agent was told.
"""
import os
import re
import sys

state = sys.argv[1]
os.makedirs(state, exist_ok=True)
brief = sys.stdin.read()
n = len([f for f in os.listdir(state) if f.startswith("brief-")]) + 1
with open(os.path.join(state, f"brief-{n}.md"), "w") as fh:
    fh.write(brief)

NAIVE = '''def unique_tags(tags):
    """Tags in first-seen order, without duplicates."""
    return list(dict.fromkeys(tags))
'''

CORRECT = '''def unique_tags(tags):
    """Tags in first-seen order, without duplicates."""
    out = []
    seen = set()
    for t in tags:
        try:
            if t in seen:
                continue
            seen.add(t)
        except TypeError:
            if t in out:
                continue
        out.append(t)
    return out
'''

workspace = os.environ["BFA_WORKSPACE"]
path = os.path.join(workspace, "catalog.py")
with open(path) as fh:
    text = fh.read()
body = CORRECT if "Feedback from the last verification" in brief else NAIVE
text, k = re.subn(r"def unique_tags\(tags\):\n(?:    .*\n|\n)*?(?=\n\ndef |\Z)", body, text, count=1)
assert k == 1, "unique_tags not found"
with open(path, "w") as fh:
    fh.write(text)
