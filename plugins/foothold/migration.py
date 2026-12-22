"""One-time migration of an fh_report installation (the plugin Foothold's report comes from).

When ``config/plugins/fh_report.yaml`` exists and ``foothold.yaml`` does not, the report's
configuration and its Discord message ids are copied over before the plugin reads its
configuration. The original files are never changed. Once ``foothold.yaml`` exists nothing
happens any more.
"""
from __future__ import annotations

import logging
import os
import re
import shutil

__all__ = ["convert_config", "migrate_from_fh_report"]

# fh_report options that the Foothold schema does not have
_REMOVED_OPTIONS = ("show_new_release",)


def convert_config(text: str) -> str:
    """fh_report.yaml -> foothold.yaml: drop removed options, rename the commands."""
    names = "|".join(_REMOVED_OPTIONS)
    text = re.sub(rf"(?m)^[ \t]*(?:{names})[ \t]*:.*(?:\r?\n|$)", "", text)
    text = re.sub(rf"(?m)^#   (?:{names}) .*\n(?:#      .*\n)*", "", text)    # their help in the header
    text = re.sub(r"\A(\ufeff?)# fh_report\.yaml[^\r\n]*", r"\1# foothold.yaml — Foothold report configuration", text)
    return text.replace("/fh_report", "/foothold")


def migrate_from_fh_report(config_dir: str, fh_report_dir: str, legacy_ids: str, log: logging.Logger) -> bool:
    """Create foothold.yaml from fh_report.yaml. Returns True if it was created.

    :param config_dir: the bot's config directory
    :param fh_report_dir: folder of the old plugin, where it keeps message_ids.json
    :param legacy_ids: message_ids.json the Foothold plugin itself may already have (it wins)
    Never raises: a failed migration is logged and tried again at the next start.
    """
    old = os.path.join(config_dir, "plugins", "fh_report.yaml")
    new = os.path.join(config_dir, "plugins", "foothold.yaml")
    if os.path.exists(new) or not os.path.isfile(old):
        return False
    try:
        with open(old, "rb") as f:
            text = convert_config(f.read().decode("utf-8"))
        # message ids first: foothold.yaml is what marks the migration as done
        old_ids = os.path.join(fh_report_dir, "message_ids.json")
        new_ids = os.path.join(config_dir, "plugins", "foothold", "message_ids.json")
        if os.path.isfile(old_ids) and not os.path.exists(new_ids) and not os.path.exists(legacy_ids):
            os.makedirs(os.path.dirname(new_ids), exist_ok=True)
            shutil.copyfile(old_ids, new_ids)
        with open(new + ".tmp", "wb") as f:
            f.write(text.encode("utf-8"))
        os.replace(new + ".tmp", new)
    except (OSError, UnicodeError) as e:
        log.error(f"Foothold: could not migrate the fh_report configuration: {e}")
        return False
    log.info(f"  => Foothold: configuration migrated from {old} to {new}. The original is unchanged.")
    return True
