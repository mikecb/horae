"""Log template mining: free-text messages become a template id plus parameters."""

from __future__ import annotations

from drain3 import TemplateMiner
from drain3.masking import MaskingInstruction
from drain3.persistence_handler import PersistenceHandler
from drain3.template_miner_config import TemplateMinerConfig

from horae.store.meta import MetaStore

_BLOB = "drain3"

# Applied in order before mining, so values that vary do not split templates.
_MASKS = [
    (r"\b(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}\b", "MAC"),
    (r"\b\d{1,3}(?:\.\d{1,3}){3}(?:[:/]\d+)?\b", "IP"),
    (r"\b[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\b", "UUID"),
    (r"\b0[xX][0-9a-fA-F]+\b", "HEX"),
    (r"\b[0-9a-fA-F]{12,}\b", "HEX"),
    (r"(?<![\w.])[-+]?\d+(?:\.\d+)?(?![\w.])", "NUM"),
]


class _MetaPersistence(PersistenceHandler):
    def __init__(self, meta: MetaStore):
        self._meta = meta

    def save_state(self, state: bytes) -> None:
        self._meta.save_blob(_BLOB, state)

    def load_state(self) -> bytes | None:
        return self._meta.load_blob(_BLOB)


class Templater:
    """Assigns each message to a template, learning templates as it goes.

    Not thread-safe; call it from the single writer thread.
    """

    def __init__(self, meta: MetaStore, max_templates: int = 4096):
        self._meta = meta
        config = TemplateMinerConfig()
        config.masking_instructions = [MaskingInstruction(p, name) for p, name in _MASKS]
        config.drain_max_clusters = max_templates
        config.snapshot_interval_minutes = 5
        config.snapshot_compress_state = True
        config.profiling_enabled = False
        self._miner = TemplateMiner(_MetaPersistence(meta), config)

    def assign(self, message: str) -> int | None:
        message = message.strip()
        if not message:
            return None
        result = self._miner.add_log_message(message)
        template_id = result["cluster_id"]
        if result["change_type"] != "none":
            self._meta.upsert_template(template_id, result["template_mined"])
        return template_id

    def flush(self) -> None:
        self._miner.save_state("flush")
