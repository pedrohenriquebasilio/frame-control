"""Lossless edits of a single Frame Control Host block.

The checksum travels with the block in the same atomic write. It detects edits,
including a changed address that still looks like one we'd generate. Never
adopt a legacy block just because its markers or directives look familiar.
"""
import hashlib
import re
import shlex
import stat


class Conflict(ValueError):
    pass


def read(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return ""
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise Conflict("~/.ssh/config is linked or not a regular file. It was left alone.")
    try:
        return path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise Conflict("Cannot safely edit ~/.ssh/config. Check its text encoding.") from None


def stamp(lines):
    digest = hashlib.sha256("\n".join(lines).encode()).hexdigest()
    return [lines[0], "# Frame Control SHA256 " + digest, *lines[1:]]


def owned(lines):
    return len(lines) >= 3 and lines == stamp([lines[0], *lines[2:]])


def split(text, alias):
    """Return the exact prefix, block and suffix. Reject ambiguous boundaries."""
    start = end = inside = None
    for match in re.finditer(r"^.*(?:\n|\Z)", text, re.M):
        line = match.group().strip()
        marker = re.fullmatch(r"# (>>>|<<<) steam-frame \(([^)]+)\) \1", line)
        if not marker:
            continue
        direction, name = marker.groups()
        if direction == ">>>":
            if inside or (name == alias and start is not None):
                raise Conflict("Duplicate or nested setup entries in ~/.ssh/config. Check the file first.")
            inside = name
            if name == alias:
                start = match.start()
        else:
            if name != inside:
                raise Conflict("Mismatched setup entries in ~/.ssh/config. Check the file first.")
            inside = None
            if name == alias:
                end = match.end()
    if inside:
        raise Conflict("Incomplete setup entry in ~/.ssh/config. Check the file first.")
    if start is None:
        return "", "", text
    return text[:start], text[start:end], text[end:]


def plan(text, alias, lines):
    """Preview and write use the same collision checks and replacement."""
    prefix, block, suffix = split(text, alias)
    for line in (prefix + suffix).splitlines():
        directive = re.match(r"^\s*host(?:\s*=\s*|\s+)(.*)", line, re.I)
        if directive:
            try:
                names = shlex.split(directive[1], comments=True)
            except ValueError:
                raise Conflict("Cannot read a Host entry in ~/.ssh/config. Check the file first.") from None
            if alias.lower() in (name.lower() for name in names):
                raise Conflict(f"SSH already uses '{alias}'. Choose another alias under Advanced.")
    old = block.splitlines()
    if block and not owned(old):
        # Never move or claim a legacy entry. Reuse it only if earlier settings
        # cannot win and an implicit default port cannot be overridden later.
        implicit_port = "  Port 22" in lines and old == [line for line in lines if line != "  Port 22"]
        earlier_settings = any(line.strip() and not line.lstrip().startswith("#") for line in prefix.splitlines())
        if not earlier_settings and (old == lines or (
                implicit_port and not re.search(r"^\s*(port|include)\b", suffix, re.I | re.M))):
            return old, text, True
        raise Conflict(f"Cannot verify the SSH entry for '{alias}'. Choose another alias under Advanced.")
    # OpenSSH takes the first value for each setting. Even an identical block
    # must precede wildcard rules added since the previous pairing.
    if not prefix and old == stamp(lines):
        return lines, text, False
    replacement = "\n".join(stamp(lines)) + "\n"
    return old[:1] + old[2:], replacement + prefix + suffix, False
