"""Typed configuration: unknown keys error; every listed key is wired.

Stale keys used to merge silently, so operators thought unused knobs still worked. Removed
settings are recorded in ``CHANGELOG.md`` rather than left as dead options.
"""

import copy
import json
import os
import plistlib
import subprocess
import sys
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import Any

import yaml

from .path_utils import normalize_absolute_path

DEFAULTS: dict[str, Any] = {
    "workspace": {
        "database": "workspace/inventory.sqlite",
        "logs_dir": "workspace/logs",
        "reports_dir": "workspace/reports",
    },
    "scanner": {
        # Entries staged per transaction during traversal: the bound on how much an interrupted
        # scan has to redo, and on how much sits in memory before it is written.
        "batch_size": 5000,
        "stay_on_filesystem": False,
        "max_file_size_for_content_analysis": 1073741824,
        "excluded_paths": [],
        "excluded_names": [],
        # Park the scan (resumable) after this many consecutive unreadable entries — the signature of
        # a drive that dropped off the bus mid-scan, which otherwise records millions of per-entry
        # errors and keeps walking for hours. 0 disables the breaker.
        "pause_after_consecutive_errors": 1000,
        # Upper bound on the set of already-entered directory identities the cycle guard keeps in
        # memory (~a tuple per directory). Beyond it new directories are descended unguarded — the
        # safe direction — rather than growing memory without limit on a tree of millions of dirs.
        "cycle_guard_max_directories": 10000000,
    },
    "hashing": {
        # Resolve to the persisted algorithm for a populated workspace, and to BLAKE3 for a new
        # one. Naming an algorithm explicitly is an assertion: a conflict requires an explicit
        # re-hash migration and is never silently ignored.
        "algorithm": "auto",
        "quick_hash_chunk_bytes": 1048576,
        "quick_hash_middle_samples": 2,
        "full_hash_block_bytes": 8388608,
        # Hash one representative per (device, inode) group and copy the verified result to every
        # other hard link to it, rather than reading the same physical bytes once per path. Gated on
        # nlink > 1, so it can only ever affect files the filesystem itself reports as shared. On a
        # snapshot-style backup drive this is the difference between reading the data once and once
        # per retained snapshot; off, every path is hashed independently.
        "hardlink_identity_reuse": True,
        # Standalone exact search only (`find-duplicates`, never `--verify`). Off until parity and
        # physical-device benchmarks pass. A small sample can only prove two same-size files differ:
        # a file skips its full read only when every independent physical file of its size has a
        # sample and none matches. See analysers/sample_elimination.py.
        "sample_elimination": {
            "enabled": False,
            "minimum_file_bytes": 16777216,  # smaller files are cheaper to hash than to sample
            "prefix_bytes": 65536,
            "sample_tail": False,  # also sample the last bytes; ignored on rotational media
            "pilot_files": 32,
            "pilot_minimum_elimination": 0.10,  # below this the cohort is hashed in full
            "maximum_cohort_files": 200000,
            # Solid-state classes for which an eligible cohort may auto-enable sampling even while the
            # explicit `enabled` switch above stays off. Only "ssd" and "nvme" are supported — rotational
            # and network storage never auto-enable, as a sample there is seeks, not savings. Empty (the
            # default) leaves auto-enable off; unsupported class names are ignored where it is read (see
            # analysers/sample_elimination.py).
            "auto_enable_storage_classes": [],
        },
        # Cross-stage per-device I/O admission (see core/io_scheduler.py). Every key is optional and
        # reproduces today's behaviour when absent; the block is spelled out here so the keys are known
        # and validated rather than merged silently.
        "io_scheduler": {
            # "auto" (default) / true apply the per-device reader bound and byte budget; false makes
            # every reservation a pass-through. A string is parsed by io_scheduler._is_enabled, where
            # "false"/"off"/"no"/"0" correctly mean off — so, unlike the bare incremental booleans, a
            # string here is a safe, documented spelling.
            "enabled": "auto",
            # Per-device in-flight byte budget. 512 MiB keeps a single device from queueing unbounded
            # read buffers across stages; 0 means unbounded.
            "max_inflight_bytes": 536870912,
            # Override the per-device reader count for solid-state classes; 0 (default) uses the storage
            # profile's full_hash_workers. Rotational and network devices are always one reader.
            "max_readers": 0,
        },
    },
    "archives": {
        # Nested archives are inventoried, never expanded (decompression-bomb safety), so there is
        # no depth to configure.
        "max_members": 100000,
        "max_declared_uncompressed_bytes": 536870912000,
    },
    "documents": {
        "max_text_characters": 2000000,
        "store_normalized_text": True,
    },
    "images": {
        "enable_perceptual_hashing": True,
        "max_pixels": 200000000,
        "create_contact_sheets": True,
        "contact_sheet_columns": 4,
        "contact_sheet_cell_pixels": 160,
        "contact_sheet_max_members": 36,
    },
    "directory_overlap": {
        "minimum_files": 5,
        "minimum_bytes": 1048576,
        "containment_threshold": 0.90,
        # Per-file column spill threshold for the directory rollup. None (the default, "missing") leaves
        # the automatic bound in effect so ordinary runs stay in memory; 0 explicitly disables spilling;
        # a positive integer is the file-count cutoff (see analysers/rollup_cache.py).
        "rollup_spill_threshold": None,
    },
    "reporting": {
        "large_file_threshold_bytes": 1073741824,
        # Replace the mount path in report and export output with "<source>", leaving the
        # source-relative path. Reports are static HTML that gets copied and shared; an absolute
        # path carries the account name and directory layout of the machine that produced it, and
        # the relative path is what a reader actually needs.
        #
        # Off by default: an operator triaging their own drive wants a path they can paste into a
        # terminal. It is a real switch either way, which the key it replaces
        # (`redact_source_root_in_reports`) never was — that one was read by nothing and reports
        # always contained full paths.
        #
        # Deliberately does NOT apply to review manifests. A manifest is the movement contract; it
        # is revalidated by absolute path and hash immediately before a file is moved, so redacting
        # it would break the one operation this tool performs. See CHANGELOG.md.
        "redact_source_paths": False,
    },
    "incremental": {
        # Reuse of unchanged signatures and content links is not optional: it is what makes a
        # rescan proportional to what changed. Only the rename heuristic is a real choice.
        "detect_renames": True,
        # Reuse of whole pipeline stages whose inputs (snapshot content, configuration, code) are
        # unchanged since a completed run. `quickstart --full` overrides it for one run.
        "reuse_unchanged_stages": True,
        # Opt-in change-proportional shadow inventory (PR 6). When true, a *completed* scan is
        # additionally folded into a per-workspace DeltaStore sidecar (see delta/live.py): one record
        # per change instead of a full copy of every entry per run. Default false, and a complete,
        # data-preserving opt-out — the legacy full-copy inventory is always written and stays
        # authoritative, every reader falls back to it, and turning this off simply stops consulting
        # the sidecar. A fold is wrapped so no shadow error can touch the scan or the legacy inventory.
        "delta_enabled": False,
        # Opt-in native directory enumeration: route the walk through
        # ``housekeeper.core.native_walk.native_names`` (supplied out of tree) instead of ``scandir``,
        # falling back to ``scandir`` when the native core is unavailable. Off by default; the native
        # core must be a genuine boolean choice, so a string here is rejected rather than treated as
        # truthy (see validate_config). See scanner.py.
        "native_walk": False,
        # Opt-in journal-assisted narrowing: when a change journal can enumerate the paths touched
        # since the last completed scan, a non-resuming rescan visits only those paths instead of
        # re-walking the whole tree. Off by default and strictly a bool. See scanner.py.
        "journal_enabled": False,
        # Opt-in elimination of the per-run inventory rewrite on a rescan that changed nothing. When a
        # completed, fully healthy baseline exists and the tree is proven metadata-identical to it
        # (either by a trusted change journal reporting zero affected directories, or by a bounded
        # streaming re-``stat`` of every entry), the rescan reuses that run's snapshot verbatim —
        # generating no new scan run and writing no ``filesystem_entries`` rows — instead of copying
        # the whole inventory forward only to classify it UNCHANGED. Off by default; any uncertainty
        # falls back to a normal scan, so it never changes what a rescan concludes, only what an
        # unchanged one costs. Strictly a bool. See delta/unchanged.py.
        "reuse_unchanged_inventory": False,
    },
    # A shell command a *scheduled* run pipes the "what changed" digest into (notify-send, mail, a
    # curl to a webhook). Empty means no notification. Housekeeper never talks to the network itself
    # and never runs this command outside a scheduler unit it printed — see schedules.py.
    "notifications": {"command": ""},
    "content_store": {
        "store_normalized_text": True,
        "compress_text": True,
        "store_image_thumbnails": True,
        "thumbnail_max_dimension": 512,
    },
    "chunking": {
        "enabled": False,
        "minimum_file_size_bytes": 134217728,
        "maximum_total_index_bytes": 10737418240,
        "common_chunk_frequency_cutoff": 10000,
        "minimum_overlap_bytes": 65536,
        "default_profile": "balanced",
        "profiles": {
            "balanced": {
                "minimum_chunk_size": 16384,
                "average_chunk_size": 65536,
                "maximum_chunk_size": 262144,
            },
            "large_binary": {
                "minimum_chunk_size": 65536,
                "average_chunk_size": 262144,
                "maximum_chunk_size": 1048576,
            },
        },
    },
    "document_similarity": {
        "enabled": True,
        "shingle_type": "word",
        "shingle_size": 5,
        "minhash_permutations": 128,
        "lsh_threshold": 0.75,
        "verification_threshold": 0.80,
        "minimum_tokens": 20,
        # Quickstart remains bounded on document-heavy archives. The explicit
        # `analyse document-minhash` command has no automatic corpus gate.
        "maximum_quickstart_documents": 50_000,
        "maximum_quickstart_tokens": 2_000_000,
    },
    "binary_similarity": {
        "tlsh_enabled": False,
        "minimum_file_size_bytes": 512,
        "maximum_file_size_bytes": 536870912,
    },
    "collections": {
        "photo_event_gap_minutes": 90,
        "work_session_gap_hours": 8,
        "acquisition_batch_gap_minutes": 30,
    },
    # Precise GPS is never read, stored or displayed by any code path, so there is no knob for it.
    "preservation": {"enabled": True},
    "review_priority": {
        "weights": {
            "recoverable_bytes": 1.0,
            "redundancy_confidence": 1.0,
            "regeneration_confidence": 1.0,
            "loss_risk": -2.0,
            "preservation_risk": -2.0,
            "review_effort": -0.5,
        }
    },
    "learning": {
        "enabled": False,
        "minimum_training_examples": 20,
        "model_type": "logistic_regression",
        "allow_protected_categories": False,
    },
    # The normalization profiles' own semantics are fixed and versioned in
    # housekeeper.normalization.* — they are part of each profile's configuration fingerprint, so
    # they cannot be config keys without invalidating stored artifacts. Only the on/off switch and
    # the size bound belong here.
    "normalization": {
        "office": {"enabled": True},
        "pdf": {"enabled": True},
        "images": {"decoded_pixel_hash": True, "orientation_normalized_hash": True},
        "archives": {"enabled": True, "max_content_bytes": 268435456},
    },
    # CSRF validation and loopback binding are unconditional; document excerpts are never rendered.
    # There is deliberately no switch to weaken any of the three.
    "dashboard": {
        "enabled": True,
        "host": "127.0.0.1",
        "port": 8765,
        "open_browser": True,
        "read_only": False,
        "page_size": 100,
        "maximum_page_size": 500,
        "allow_non_loopback": False,
    },
    "graph": {
        "enabled": True,
        "default_max_nodes": 500,
        "hard_max_nodes": 5000,
        "default_max_edges": 2000,
        "hard_max_edges": 20000,
        "minimum_edge_confidence": 0.70,
    },
    "performance": {
        "storage_profile": "auto",
        # Worker counts live here and nowhere else. Top-level duplicates of these keys used to
        # shadow the profile unconditionally, so selecting "ssd" still ran full_hash_workers=1;
        # an operator who wants to depart from the profile now says so in `overrides`.
        # SHA-256 (with SHA-NI) sustains ~1.5–2 GB/s per core and hashlib releases the GIL, so hash
        # threads scale on fast storage until the device saturates. The counts below are the plan's
        # proposed defaults pending a per-machine `benchmark_hashing --workers` sweep (see
        # docs/performance.md); an operator who has measured their drive sets `overrides`. A rotational
        # disk stays at one worker — concurrent reads there are seeks, not throughput.
        # traversal_workers offloads scandir+stat (which release the GIL) to a small pool so a walk
        # of high-latency storage overlaps its I/O; 1 keeps the single-threaded walk exactly. A
        # rotational disk stays at 1 — parallel directory reads there are competing seeks.
        "profiles": {
            "hdd": {"full_hash_workers": 1, "parser_workers": 2, "traversal_workers": 1},
            "ssd": {"full_hash_workers": 8, "parser_workers": 4, "traversal_workers": 4},
            "nvme": {"full_hash_workers": 16, "parser_workers": 6, "traversal_workers": 8},
            "network": {"full_hash_workers": 1, "parser_workers": 2, "traversal_workers": 4},
        },
        "overrides": {},
        "batch_size": 1000,
        "database_writer_queue_size": 10000,
        "parser_timeout_seconds": 60,
        "parser_memory_limit_mb": 1024,
    },
}

#: Maps whose keys the operator names. The value shape is still checked, against the template.
_TEMPLATED_MAPS = {
    ("performance", "profiles"): ("hdd",),
    ("chunking", "profiles"): ("balanced",),
}
#: Maps whose keys are validated where they are used, not against a fixed schema.
_FREE_FORM_MAPS = {("performance", "overrides")}


@dataclass(frozen=True)
class AppConfig:
    data: dict[str, Any]
    workspace: Path

    @property
    def database_path(self) -> Path:
        return (
            self.workspace / self.data["workspace"]["database"]
            if not Path(self.data["workspace"]["database"]).is_absolute()
            else Path(self.data["workspace"]["database"])
        )

    def section(self, name: str) -> dict[str, Any]:
        return self.data[name]


def merge_configs(base: dict, override: dict) -> dict:
    result = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge_configs(result[key], value)
        else:
            result[key] = value
    return result


def _unknown_keys(data: dict, schema: dict, prefix: tuple[str, ...] = ()) -> list[str]:
    """Every key in ``data`` that ``schema`` does not define, fully qualified.

    A stale key used to merge straight through, so a config still setting a knob that was removed
    (or misspelling one that exists) looked like it had taken effect. This is what makes the
    "every key here is read by something" claim in the module docstring enforceable.
    """
    unknown: list[str] = []
    for key, value in data.items():
        path = prefix + (str(key),)
        if key not in schema:
            unknown.append(".".join(path))
            continue
        if not isinstance(value, dict) or not isinstance(schema[key], dict):
            continue
        if path in _FREE_FORM_MAPS:
            continue
        if path in _TEMPLATED_MAPS:
            template_name = _TEMPLATED_MAPS[path][0]
            template = schema[key][template_name]
            for name, entry in value.items():
                if isinstance(entry, dict):
                    unknown.extend(_unknown_keys(entry, template, path + (str(name),)))
            continue
        unknown.extend(_unknown_keys(value, schema[key], path))
    return unknown


def validate_config(config: dict) -> None:
    unknown = _unknown_keys(config, DEFAULTS)
    if unknown:
        raise ValueError(
            "unknown configuration key(s): "
            + ", ".join(sorted(unknown))
            + " — see CHANGELOG.md for keys removed because nothing read them"
        )
    for section in config.values():
        if isinstance(section, dict):
            for key, value in section.items():
                if (
                    (
                        "bytes" in key
                        or "seconds" in key
                        or key
                        in {
                            "max_members",
                            "batch_size",
                            "maximum_quickstart_documents",
                            "maximum_quickstart_tokens",
                        }
                    )
                    and isinstance(value, int)
                    and value < 0
                ):
                    raise ValueError(f"negative limit: {key}")
    # ``auto`` resolves against the persisted workspace setting (BLAKE3 for a new workspace).
    # Concrete algorithms remain valid for explicit selection and compatibility.
    allowed_algorithms = {"auto", "blake3", "sha256", "sha512", "blake2b"}
    if config["hashing"]["algorithm"].lower() not in allowed_algorithms:
        raise ValueError("unsupported hash algorithm")
    if (
        config["graph"]["default_max_nodes"] > config["graph"]["hard_max_nodes"]
        or config["graph"]["default_max_edges"] > config["graph"]["hard_max_edges"]
    ):
        raise ValueError("graph defaults exceed hard limits")
    sampling = config["hashing"]["sample_elimination"]
    for name in ("minimum_file_bytes", "prefix_bytes", "pilot_files", "maximum_cohort_files"):
        if not isinstance(sampling[name], int) or isinstance(sampling[name], bool) or sampling[name] < 1:
            raise ValueError(f"hashing.sample_elimination.{name} must be a positive integer")
    if not 0 <= float(sampling["pilot_minimum_elimination"]) <= 1:
        raise ValueError("hashing.sample_elimination.pilot_minimum_elimination must be between 0 and 1")
    if config["dashboard"]["page_size"] > config["dashboard"]["maximum_page_size"]:
        raise ValueError("dashboard page size exceeds maximum")
    _validate_acceleration(config)


#: ``io_scheduler.enabled`` spellings. A string is accepted only if it is one of these, so a typo
#: cannot silently flip to the on-branch. Mirrors io_scheduler._is_enabled's vocabulary.
_IO_SCHEDULER_ENABLED_STRINGS = frozenset(
    {"auto", "on", "off", "true", "false", "yes", "no", "0", "1", "enabled", "disabled"}
)
#: The storage classes sample-elimination auto-enable actually supports. Mirrors
#: analysers/sample_elimination._AUTO_ENABLE_SUPPORTED.
_AUTO_ENABLE_SUPPORTED_CLASSES = frozenset({"ssd", "nvme"})


def _require_strict_bool(value: Any, name: str) -> None:
    """Reject anything but a real ``bool`` for a toggle read with raw truthiness.

    ``incremental.native_walk`` / ``journal_enabled`` / ``delta_enabled`` are consulted with a plain
    ``if section.get(key)``. A YAML string such as ``"false"`` is a non-empty string and therefore
    truthy, so it would silently *enable* the feature the operator meant to turn off. These keys
    must be genuine booleans.
    """
    if not isinstance(value, bool):
        raise ValueError(  # noqa: TRY004 — config contract raises ValueError for bad types
            f"{name} must be a boolean (true/false), not {value!r} — a quoted string like "
            '"false" is truthy and would enable the feature'
        )


def _validate_acceleration(config: dict) -> None:
    """Validate the data-plane / incremental acceleration toggles added as first-class settings."""
    incremental = config["incremental"]
    for key in ("native_walk", "journal_enabled", "delta_enabled", "reuse_unchanged_inventory"):
        _require_strict_bool(incremental[key], f"incremental.{key}")

    io_cfg = config["hashing"]["io_scheduler"]
    if not isinstance(io_cfg, dict):
        raise ValueError("hashing.io_scheduler must be a mapping")  # noqa: TRY004 — config contract raises ValueError for bad types
    enabled = io_cfg["enabled"]
    if not isinstance(enabled, bool):
        if not isinstance(enabled, str):
            raise ValueError("hashing.io_scheduler.enabled must be a boolean or a known string")  # noqa: TRY004 — config contract raises ValueError for bad types
        if enabled.strip().lower() not in _IO_SCHEDULER_ENABLED_STRINGS:
            raise ValueError(
                "hashing.io_scheduler.enabled must be a boolean or one of "
                f"{sorted(_IO_SCHEDULER_ENABLED_STRINGS)}"
            )
    for key in ("max_inflight_bytes", "max_readers"):
        value = io_cfg[key]
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"hashing.io_scheduler.{key} must be a non-negative integer")

    classes = config["hashing"]["sample_elimination"]["auto_enable_storage_classes"]
    if not isinstance(classes, (list, tuple)):
        raise ValueError(  # noqa: TRY004 — config contract raises ValueError for bad types
            "hashing.sample_elimination.auto_enable_storage_classes must be a list of "
            "storage classes"
        )
    for name in classes:
        if not isinstance(name, str) or name.strip().lower() not in _AUTO_ENABLE_SUPPORTED_CLASSES:
            raise ValueError(
                f"unsupported auto-enable storage class: {name!r} "
                f"(supported: {sorted(_AUTO_ENABLE_SUPPORTED_CLASSES)})"
            )

    spill = config["directory_overlap"]["rollup_spill_threshold"]
    if (
        spill is not None
        and spill != ""
        and (not isinstance(spill, int) or isinstance(spill, bool) or spill < 0)
    ):
        raise ValueError(
            'directory_overlap.rollup_spill_threshold must be null/"" (auto) or a '
            "non-negative integer"
        )


def resolve_workspace_paths(config: AppConfig) -> AppConfig:
    return config


def load_config(
    config_path: Path | None = None, workspace_override: Path | None = None
) -> AppConfig:
    # Deep-copy so callers that mutate a config section never corrupt the shared DEFAULTS.
    data = copy.deepcopy(DEFAULTS)
    if config_path:
        with Path(config_path).open(encoding="utf-8") as fh:
            data = merge_configs(DEFAULTS, yaml.safe_load(fh) or {})
    validate_config(data)
    workspace = normalize_absolute_path(workspace_override or Path.cwd())
    return AppConfig(data, workspace)


def config_fingerprint(config: AppConfig) -> str:
    return sha256(json.dumps(config.data, sort_keys=True, default=str).encode()).hexdigest()


#: Sustained hashing throughput above which storage is treated as solid-state. Rotational disks and
#: network shares do not reach this on a mixed corpus once seek time is included; an SSD clears it
#: comfortably. Deliberately well clear of both, because the penalty for guessing wrong is real work.
SSD_BYTES_PER_SECOND = 200_000_000
#: And above which it is treated as NVMe, worth more hash threads still. Set where a real SSD tops out
#: and a fast NVMe drive keeps going. Note the sample this compares against is measured with the
#: *current* worker count, so a drive climbs hdd → ssd → nvme over successive runs rather than in one
#: leap — which is the safe direction (never more threads than a measurement has justified).
NVME_BYTES_PER_SECOND = 1_500_000_000

_NETWORK_FILESYSTEMS = frozenset(
    {"9p", "afs", "ceph", "cifs", "glusterfs", "nfs", "nfs4", "smb3", "sshfs"}
)


def observed_profile(bytes_per_second: float | None) -> str | None:
    """Which profile a measured hashing throughput implies, or None if it implies nothing.

    A ladder, not a single threshold: a measurement can only ever *promote* toward more concurrency,
    and only as far as the throughput it actually observed warrants.
    """
    if not bytes_per_second or bytes_per_second <= 0:
        return None
    if bytes_per_second >= NVME_BYTES_PER_SECOND:
        return "nvme"
    if bytes_per_second >= SSD_BYTES_PER_SECOND:
        return "ssd"
    return None


def performance_profile(
    config: AppConfig,
    source_root: Path | None = None,
    measured_bytes_per_second: float | None = None,
) -> dict[str, int | str]:
    """The worker counts for this source root: the profile, then any explicit overrides.

    ``measured_bytes_per_second`` is what a *previous* run of this source actually achieved. It is
    the third option the optimisation plan left open — adapt from real hash operations rather than
    from a probe — and it is applied one run late on purpose. Measuring at the start of a run is what
    the deleted 18.6-second ``rglob`` probe did; measuring during a run and resizing a live worker
    pool means the number that sized the work in flight changes under it. Recording what happened and
    using it next time costs nothing and converges after one scan.
    """
    performance = config.section("performance")
    profile = str(performance.get("storage_profile", "auto")).lower()
    if profile == "auto":
        detected = _profile_from_path(source_root)
        # A fast network share is still a network share: its latency and failure behavior call for
        # the network traversal/parser profile even if sequential hashing happens to benchmark at
        # SSD throughput. Measurements promote only otherwise-local storage.
        profile = (
            "network"
            if detected == "network"
            else observed_profile(measured_bytes_per_second) or detected
        )
    if profile not in performance["profiles"]:
        raise ValueError(f"unknown storage profile: {profile}")
    selected: dict[str, int | str] = {
        key: int(value) for key, value in performance["profiles"][profile].items()
    }
    for key, value in (performance.get("overrides") or {}).items():
        if key not in selected:
            raise ValueError(
                f"unknown performance override: {key} (expected one of {sorted(selected)})"
            )
        selected[key] = int(value)
    selected["profile_name"] = profile
    return selected


def _profile_from_path(source_root: Path | None) -> str:
    """Classify network paths, then query cached read-only device metadata.

    This replaces a probe that walked the whole tree with ``rglob`` and opened files until it had
    read 8 MiB — measured at **18.6 s of a 32 s scan** on a tree of small files, because a byte
    budget is unreachable when every file is tiny. Tuning that costs more than the work it tunes
    is not tuning.

    Linux sysfs and macOS ``diskutil`` can distinguish rotational and solid-state storage without
    opening source files. Unsupported or ambiguous devices keep the conservative HDD profile.
    """
    if source_root is None:
        return "hdd"
    text = str(source_root).lower()
    if text.startswith(("//", "\\\\", "/net/", "/nfs/", "/smb/")):
        return "network"
    return _profile_from_device(source_root) or "hdd"


def _mount_root(path: Path) -> Path:
    """Nearest ancestor on the same device, used as a stable device-probe target."""
    current = path.resolve()
    device = current.stat().st_dev
    while current.parent != current:
        try:
            if current.parent.stat().st_dev != device:
                break
        except OSError:
            break
        current = current.parent
    return current


def _profile_from_device(source_root: Path) -> str | None:
    """Best-effort, read-only SSD/NVMe detection; ``None`` preserves the HDD fallback."""
    try:
        mount = _mount_root(source_root)
        return _profile_for_device(sys.platform, mount.stat().st_dev, str(mount))
    except (OSError, ValueError):
        return None


@lru_cache(maxsize=64)
def _profile_for_device(platform: str, device: int, mount: str) -> str | None:
    if platform.startswith("linux"):
        if _linux_filesystem_type(mount) in _NETWORK_FILESYSTEMS:
            return "network"
        try:
            node = Path(f"/sys/dev/block/{os.major(device)}:{os.minor(device)}").resolve()
            rotational = (node / "queue" / "rotational").read_text(encoding="ascii").strip()
            if rotational == "1":
                return "hdd"
            if rotational == "0":
                return "nvme" if "nvme" in str(node).lower() else "ssd"
        except OSError:
            return None
    elif platform == "darwin":
        try:
            result = subprocess.run(
                ["diskutil", "info", "-plist", mount],
                capture_output=True,
                check=False,
                timeout=2,
            )
            if result.returncode != 0:
                return None
            info = plistlib.loads(result.stdout)
            filesystem = " ".join(
                str(info.get(key) or "")
                for key in ("FilesystemType", "TypeBundle", "BusProtocol", "DeviceProtocol")
            ).lower()
            if any(
                token in filesystem
                for token in ("smb", "nfs", "webdav", "afp", "network", "cifs")
            ):
                return "network"
            if info.get("SolidState") is False:
                return "hdd"
            if info.get("SolidState") is True:
                transport = str(
                    info.get("BusProtocol") or info.get("DeviceProtocol") or ""
                ).lower()
                return "nvme" if "nvme" in transport or "pci" in transport else "ssd"
        except (
            AttributeError,
            OSError,
            plistlib.InvalidFileException,
            subprocess.TimeoutExpired,
        ):
            return None
    return None


def _linux_filesystem_type(mount: str) -> str | None:
    """Filesystem type for an exact Linux mount point, without opening source content."""
    try:
        lines = Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        left, separator, right = line.partition(" - ")
        fields = left.split()
        if not separator or len(fields) < 5:
            continue
        mount_point = (
            fields[4]
            .replace(r"\040", " ")
            .replace(r"\011", "\t")
            .replace(r"\134", "\\")
        )
        if mount_point == mount:
            return right.split()[0].lower() if right.split() else None
    return None
