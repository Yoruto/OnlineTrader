"""Phase 2 deterministic TWAP quantity scheduler.

Computes cumulative allowed release quantity purely from runtime-injected
active execution elapsed time (``active_elapsed_ms``), so pauses during market
close, auction, halt, or stale feeds never trigger burst catch-up orders on
resume.
"""

from __future__ import annotations


def compute_twap_cumulative_release(
    initial_qty: int,
    *,
    active_elapsed_ms: int,
    duration_seconds: int,
    slices: int,
    min_slice_qty: int = 1,
) -> tuple[int, str]:
    """Return ``(cumulative_release_qty, reason_code)`` for a TWAP schedule.

    Properties:
    - Monotonic non-decreasing in ``active_elapsed_ms`` and bounded in ``[0, initial_qty]``.
    - Releases slice 1 immediately at ``active_elapsed_ms == 0`` (no dead initial wait)
      and spaces the remaining ``effective_slices - 1`` intervals evenly across
      ``duration_seconds`` so the final slice is released at
      ``active_elapsed_ms >= duration_seconds * 1000``.
    - Guarantees each slice increment is at least ``min_slice_qty`` whenever
      ``initial_qty >= min_slice_qty``.
    """
    total = max(0, int(initial_qty))
    if total <= 0:
        return 0, 'TWAP_EMPTY_TARGET'

    min_slice = max(1, int(min_slice_qty))
    requested_slices = max(1, int(slices))
    duration_ms = max(1_000, int(duration_seconds) * 1_000)
    elapsed_ms = max(0, int(active_elapsed_ms))

    if requested_slices <= 1 or total <= min_slice:
        return total, 'TWAP_SINGLE_SLICE'

    if elapsed_ms >= duration_ms:
        return total, 'TWAP_FINAL_TAIL'

    effective_slices = min(requested_slices, max(1, total // min_slice))
    if effective_slices <= 1:
        return total, 'TWAP_SINGLE_SLICE'

    # Release slice 1 at t=0 and advance across (effective_slices - 1) equal
    # intervals so slices 1..(N-1) occur in [0, duration_ms) and slice N
    # (TWAP_FINAL_TAIL) releases at elapsed_ms >= duration_ms.
    intervals = effective_slices - 1
    slice_index = min(effective_slices - 1, (elapsed_ms * intervals) // duration_ms + 1)
    cumulative = (total * slice_index) // effective_slices
    if slice_index >= 1:
        cumulative = max(cumulative, min(total, min_slice))
    cumulative = min(total, cumulative)
    return cumulative, f'TWAP_SLICE_{slice_index}_OF_{effective_slices}'
