# SPDX-License-Identifier: MIT
"""Keep private infrastructure names out of this public repository.

The rules describe shapes (a numbered node, a VLAN with its number, a path into the recovery
copy), never the names themselves. A finding prints the file, the line and the rule, not the
text that matched, so neither this file nor a CI log is a list of private names. A name with no
shape of its own, such as a single word for a host, is caught only in the phrases listed below:
read your own text too. What to write instead: docs/runbooks/README.md, "Private names".
"""

import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parent.parent
DOCUMENTS = (".md",)
MANIFESTS = (".yaml", ".yml", ".json", ".sh", ".py")


class Rule(NamedTuple):
    name: str
    pattern: re.Pattern[str]
    suffixes: tuple[str, ...] = ()  # empty: every file


def rule(name: str, pattern: str, suffixes: tuple[str, ...] = ()) -> Rule:
    return Rule(name, re.compile(pattern), suffixes)


OCTET = r"(?:25[0-5]|2[0-4]\d|1?\d?\d)"
RULES = (
    rule("numbered node", r"(?i)\bnode\d+\b|\bvm-[a-z0-9]+-[a-z]+\d+\b"),
    rule(
        "node chosen by its name; use a label",
        r"\bkey:\s*[\"']?kubernetes\.io/hostname\b|\bkubernetes\.io/hostname[\"']?\s*[:=]\s*[\"']?\w"
        r"|\bnodeName:\s*[\"']?[a-z]",
        MANIFESTS,
    ),
    rule("numbered VLAN", r"(?i)\bvlan(?:\s+id)?[ _-]?\d+\b"),
    rule("host network interface", r"\b(?:enp\d+s\d+|ens\d+|eno\d+|enx[0-9a-f]{12})"),
    # The general private ranges may stay in network policies; an address or a smaller network not.
    rule(
        "private address",
        rf"(?<![\d.])(?:10\.{OCTET}|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.{OCTET}\.{OCTET}(?![\d.])"
        r"(?!/(?:8|12|16)\b)",
    ),
    rule("hardware address", r"(?i)(?<![0-9a-f:])(?:[0-9a-f]{2}[:-]){5}[0-9a-f]{2}(?![0-9a-f:-])"),
    rule(
        "private repository",
        r"(?<!registry\.vallery\.net/)\bjvallery/(?!(?:weather|mirror)-|(?:weather|verdify-platform)(?![\w-]))"
        r"[A-Za-z]",
    ),
    rule("place of the secret bundle", r"(?<![\w/-])secrets/[a-z]"),
    rule("another project's database", r"\b(?!weather-)[a-z]+(?:-[a-z0-9]+)*-(?:db|pg)-\d+\b"),
    rule("another project's namespace", r"(?<![\w-])[a-z]+-prod(?![\w-])"),
    # Manifests and drill programs need these two to work; a runbook takes a placeholder.
    rule("recovery copy", r"\b[a-z0-9]+-custody-[a-z]|\b[a-z]+-custody/|s3://[a-z]", DOCUMENTS),
    rule("storage class", r"\blonghorn-[a-z0-9]", DOCUMENTS),
    rule(
        "name of the storage server",
        r"\b(?!(?:The|Static|Soft|Each|One|No)\b)[A-Z][a-z]+ (?:staging share|NFS\b|NAS\b)",
        DOCUMENTS,
    ),
    rule("hosts of a placement", r"\bplaced (?:it|them|\w+) on (?!an?\b|the\b)[a-z]", DOCUMENTS),
    # The site shows the town itself; a document does not have to.
    rule("town of the station", r"\b[Ww]eather in [A-Z][a-z]", DOCUMENTS),
)
# (path prefix, rule): text that has to be there.
ALLOWED = (
    # Copies of the reusable workflows name their source; so does the shared Renovate policy.
    (".github/workflows/", "private repository"),
    ("renovate.json", "private repository"),
    # One comment, removed with the next change of the cluster manifest.
    ("deploy/k8s/database/cluster.yaml", "private repository"),
)
# The one manifest line that has to give the network attachment its real name.
ATTACHMENT = re.compile(r"^\s+k8s\.v1\.cni\.cncf\.io/networks: \S+$")
# A placeholder is what a document writes instead of a name.
PLACEHOLDER = re.compile(r"<[a-z]+(?:-[a-z]+)*>")
GENERATED = ("uv.lock", "requirements.lock", "pnpm-lock.yaml", "supply-chain/licenses.json")


def findings(path: str, text: str) -> Iterator[tuple[int, str]]:
    """Line number and rule name of each finding, without the text that matched."""
    if path.endswith(GENERATED):
        return
    rules = [
        r
        for r in RULES
        if (not r.suffixes or path.endswith(r.suffixes))
        and not any(path.startswith(prefix) and r.name == name for prefix, name in ALLOWED)
    ]
    for number, line in enumerate(text.splitlines(), 1):
        for r in rules:
            if r.name == "numbered VLAN" and path.startswith("deploy/") and ATTACHMENT.match(line):
                continue
            if r.pattern.search(PLACEHOLDER.sub("<>", line)):
                yield number, r.name


def main(root: Path = ROOT) -> int:
    # Tracked files, and new ones that a commit would add.
    listed = subprocess.check_output(
        ["git", "-C", str(root), "ls-files", "-z", "--cached", "--others", "--exclude-standard"]
    )
    count = files = 0
    for path in sorted({p for p in listed.decode().split("\0") if p}):
        file = root / path
        if file.is_symlink() or not file.is_file():
            continue
        try:
            text = file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue  # an image or a font
        files += 1
        for number, name in findings(path, text):
            count += 1
            print(f"{path}:{number}: {name}")
    if count:
        print(
            f"{count} private name(s) in a public repository. Use a label or a placeholder: "
            'docs/runbooks/README.md, "Private names".',
            file=sys.stderr,
        )
        return 1
    print(f"No private names in {files} files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
