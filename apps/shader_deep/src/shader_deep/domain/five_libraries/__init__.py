"""历史五库领域入口: 字段、引用与包校验."""

from shader_deep.domain.five_libraries.models import (
    Alternative,
    Element,
    Feature,
    FiveLibraries,
    Issue,
    Mechanism,
    MechanismRef,
    Participant,
    Relation,
    Sketch,
)
from shader_deep.domain.five_libraries.references import LibraryValidationError, parse_references
from shader_deep.domain.five_libraries.validation import object_index, validate_libraries

__all__ = [
    "Alternative",
    "Element",
    "Feature",
    "FiveLibraries",
    "Issue",
    "LibraryValidationError",
    "Mechanism",
    "MechanismRef",
    "Participant",
    "Relation",
    "Sketch",
    "object_index",
    "parse_references",
    "validate_libraries",
]
