"""Generic immutable primitives shared by body construction paths.

Pilot-specific models, constants, codecs, and closure logic live in
the private pre-rc7 history and are not distributed by the public framework.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class BodyFidelity:
    retained_source_lines: int
    candidate_source_lines: int
    exact_line_match_count: int
    modified_line_count: int
    added_line_count: int
    removed_line_count: int
    fidelity_ratio: float

    def __post_init__(self) -> None:
        values = (
            self.retained_source_lines,
            self.candidate_source_lines,
            self.exact_line_match_count,
            self.modified_line_count,
            self.added_line_count,
            self.removed_line_count,
        )
        if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in values):
            raise ValueError("fidelity counts must be non-negative integers")
        if not isinstance(self.fidelity_ratio, (int, float)) or not 0 <= self.fidelity_ratio <= 1:
            raise ValueError("fidelity_ratio must be between zero and one")
        expected = self.exact_line_match_count / self.retained_source_lines if self.retained_source_lines else 0.0
        if abs(float(self.fidelity_ratio) - expected) > 1e-12:
            raise ValueError("fidelity_ratio does not match exact lines")

    def to_dict(self) -> dict[str, object]:
        return {
            "retained_source_lines": self.retained_source_lines,
            "candidate_source_lines": self.candidate_source_lines,
            "exact_line_match_count": self.exact_line_match_count,
            "modified_line_count": self.modified_line_count,
            "added_line_count": self.added_line_count,
            "removed_line_count": self.removed_line_count,
            "fidelity_ratio": self.fidelity_ratio,
        }


__all__ = ["BodyFidelity"]
