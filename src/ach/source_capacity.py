"""Bounded private source-cache accounting; no global resource settings."""
from dataclasses import dataclass, field
import os
from pathlib import Path
import shutil
import stat

MAX_SNAPSHOT_BYTES = 1_000_000_000
MAX_CACHE_BYTES = 2_000_000_000
MIN_FREE_BYTES = 1_000_000_000
MIN_TRANSFER_BYTES = 128_000_000
MAX_CACHE_ENTRIES = 250_000


class CapacityError(ValueError):
    def __init__(self, status, dimension):
        self.status, self.dimension = status, dimension
        super().__init__(dimension)


def cache_bytes(root):
    """Stat regular files only; tolerate files atomically renamed by Git."""
    root = Path(root)
    if root.is_symlink():
        raise ValueError('cache root link refused')
    total = entries = 0
    def fail(error):
        if not isinstance(error, FileNotFoundError):
            raise error
    for directory, dirs, names in os.walk(root, followlinks=False, onerror=fail):
        for name in dirs + names:
            entries += 1
            if entries > MAX_CACHE_ENTRIES:
                raise CapacityError('capacity_exceeded', 'cache_entry_count')
            try:
                info = (Path(directory) / name).lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
            elif not stat.S_ISDIR(info.st_mode):
                raise ValueError('non-regular cache entry refused')
    return total


@dataclass
class SourceBudget:
    sources: Path
    free_at_start: int
    cache_at_start: int
    snapshot_bytes: int
    peak_cache_bytes: int = 0
    min_free_seen: int = field(default=0)

    @staticmethod
    def preview(sources):
        """Describe the cache budget without creating or contacting a source."""
        sources = Path(sources)
        used, capacity_error = None, None
        if sources.is_symlink():
            capacity_error = CapacityError('source_integrity_unavailable', 'cache_entry_integrity')
        else:
            try:
                used = cache_bytes(sources)
            except CapacityError as error:
                capacity_error = error
            except ValueError:
                # Cache shape is unsafe or unverifiable. Keep queries available,
                # but make the unknown size prevent any acquisition budget.
                capacity_error = CapacityError('source_integrity_unavailable', 'cache_entry_integrity')
        filesystem = sources
        while not filesystem.exists():
            if filesystem == filesystem.parent:
                raise ValueError('source cache has no existing filesystem parent')
            filesystem = filesystem.parent
        if filesystem.is_symlink() or not filesystem.is_dir():
            raise ValueError('source cache filesystem path is not a regular directory')
        free = shutil.disk_usage(filesystem).free
        remaining = max(0, MAX_CACHE_BYTES - used) if used is not None else None
        budget = min(MAX_SNAPSHOT_BYTES, free // 20, remaining) if remaining is not None else None
        if capacity_error is not None:
            status, dimension, budget = capacity_error.status, capacity_error.dimension, None
        elif free < MIN_FREE_BYTES + MIN_TRANSFER_BYTES:
            status, dimension, budget = 'disk_insufficient', 'free_space_reserve', 0
        elif remaining < MIN_TRANSFER_BYTES:
            status, dimension, budget = 'capacity_exceeded', 'total_source_cache', 0
        elif budget < MIN_TRANSFER_BYTES:
            status, dimension, budget = 'disk_insufficient', 'five_percent_transfer_budget', 0
        else:
            status, dimension = 'ready', None
        return {'status': status, 'dimension': dimension, 'filesystem_free_bytes': free,
                'source_cache_bytes': used, 'source_cache_limit_bytes': MAX_CACHE_BYTES,
                'source_cache_bytes_scope': 'entire_sources_directory_at_preflight_including_temporary_transfers',
                'source_cache_remaining_bytes': remaining, 'max_snapshot_bytes': MAX_SNAPSHOT_BYTES,
                'snapshot_budget_bytes': budget, 'minimum_transfer_bytes': MIN_TRANSFER_BYTES,
                'source_cache_entry_limit': MAX_CACHE_ENTRIES,
                'free_space_reserve_bytes': MIN_FREE_BYTES, 'free_fraction_denominator': 20,
                'expected_wire_bytes': None,
                'expected_wire_bytes_status': 'unknown_before_fixed_snapshot'}

    @classmethod
    def plan(cls, sources):
        sources = Path(sources)
        preview = cls.preview(sources)
        if preview['status'] != 'ready':
            raise CapacityError(preview['status'], preview['dimension'])
        return cls(sources, preview['filesystem_free_bytes'], preview['source_cache_bytes'],
                   preview['snapshot_budget_bytes'], preview['source_cache_bytes'],
                   preview['filesystem_free_bytes'])

    def check(self):
        used = cache_bytes(self.sources)
        free = shutil.disk_usage(self.sources).free
        self.peak_cache_bytes = max(self.peak_cache_bytes, used)
        self.min_free_seen = min(self.min_free_seen, free)
        if free < MIN_FREE_BYTES:
            raise CapacityError('disk_insufficient', 'free_space_reserve')
        if used > MAX_CACHE_BYTES:
            raise CapacityError('capacity_exceeded', 'total_source_cache')
        if used - self.cache_at_start > self.snapshot_bytes:
            raise CapacityError('capacity_exceeded', 'transfer_aggregate_bytes')

    def receipt(self):
        return {'policy': 'ach.source-capacity/1', 'free_at_start': self.free_at_start,
                'cache_at_start': self.cache_at_start, 'snapshot_bytes': self.snapshot_bytes,
                'child_file_bytes': self.snapshot_bytes, 'source_cache_max_bytes': MAX_CACHE_BYTES,
                'free_space_reserve_bytes': MIN_FREE_BYTES, 'free_fraction_denominator': 20,
                'peak_observed_cache_bytes': self.peak_cache_bytes, 'min_observed_free_bytes': self.min_free_seen,
                'monitor_interval_seconds': 0.2, 'aggregate_hard_os_quota': False}
