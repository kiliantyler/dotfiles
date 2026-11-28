#!/usr/bin/env python3
"""Register shared hooks in T3's personal Antigravity profiles."""
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def sync(home):
    source = home / ".gemini/config/hooks.json"
    if not source.is_file():
        return
    shared_hooks = json.loads(source.read_text())
    managed_commands = {
        "coding-agents": "/.hindsight/coding-agents/dist/",
        "t3-pr-watch": "/.agents/hooks/t3-pr-watch.sh",
    }

    profiles = home / ".t3/userdata/providers/antigravity"
    for rules in profiles.glob("*/GEMINI.md"):
        if not rules.is_symlink() or rules.resolve() != (home / ".gemini/GEMINI.md").resolve():
            continue
        target = rules.parent / "config/hooks.json"
        if target.is_symlink() or not target.parent.is_dir():
            continue
        profile_hooks = json.loads(target.read_text()) if target.exists() else {}
        updated = profile_hooks.copy()
        for group, marker in managed_commands.items():
            owned = profile_hooks.get(group)
            if owned is not None and marker not in json.dumps(owned):
                continue
            if group in shared_hooks:
                updated[group] = shared_hooks[group]
            else:
                updated.pop(group, None)
        if updated == profile_hooks:
            continue
        with NamedTemporaryFile(mode="w", dir=target.parent, delete=False) as handle:
            json.dump(updated, handle, indent=2)
            handle.write("\n")
        os.replace(handle.name, target)


if __name__ == "__main__":
    sync(Path.home())
