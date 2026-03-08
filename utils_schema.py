"""
utils_schema.py — robust schema inference for arbitrary Excel column names.

Strategy: fuzzy synonym matching.  Each Excel column is scored against
every known field; the highest-scoring assignment wins.  Columns can be
named anything reasonable (e.g. "Site name (Street)", "Latitude", "zip code",
"Nearest Tesla Supercharger (mi)") and will be correctly detected.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

import pandas as pd


# ══════════════════════════════════════════════════════════════════
#  SCHEMA MAP  (logical → actual column name)
# ══════════════════════════════════════════════════════════════════

@dataclass
class ExcelSchemaMap:
    """
    Resolved mapping: logical field name → actual DataFrame column name.
    None means the column was not found.
    """
    # ── My-site fields ───────────────────────────────────────────
    site_id:    Optional[str] = None   # explicit id col if present
    site_name:  Optional[str] = None   # human label / name
    street:     Optional[str] = None   # street address
    city:       Optional[str] = None
    state:      Optional[str] = None   # 2-letter code
    state_full: Optional[str] = None   # "Alabama" etc.
    zip_code:   Optional[str] = None
    lat:        Optional[str] = None
    lng:        Optional[str] = None

    # ── Tesla-station fields (optional, rarely in Excel) ──────────
    tesla_site_id: Optional[str] = None
    tesla_name:    Optional[str] = None
    tesla_street:  Optional[str] = None
    tesla_city:    Optional[str] = None
    tesla_state:   Optional[str] = None
    tesla_zip:     Optional[str] = None
    tesla_lat:     Optional[str] = None
    tesla_lng:     Optional[str] = None

    # ── Distance ─────────────────────────────────────────────────
    distance_miles: Optional[str] = None

    # ── Convenience ──────────────────────────────────────────────
    def found(self) -> list[str]:
        return [f for f, v in self.__dict__.items() if v is not None]

    def missing_critical(self) -> list[str]:
        """Return list of required groups that were not found."""
        missing = []
        if self.lat is None or self.lng is None:
            missing.append("lat/lng (required for distance matching)")
        if self.street is None and self.site_name is None:
            missing.append("street/site_name (at least one required)")
        return missing

    def __str__(self) -> str:
        lines = ["ExcelSchemaMap:"]
        for k, v in self.__dict__.items():
            lines.append(f"  {k:20s} → {v or '(not found)'}")
        return "\n".join(lines)


# ══════════════════════════════════════════════════════════════════
#  SYNONYM LISTS
# ══════════════════════════════════════════════════════════════════

_SYNONYMS: dict[str, list[str]] = {
    # ── my-site ──────────────────────────────────────────────────
    "site_id": [
        "site_id", "site id", "location_id", "my id", "id",
    ],
    "site_name": [
        "site name", "name", "site",
    ],
    "street": [
        "site name (street)", "street", "address", "addr",
        "street address", "street_address",
    ],
    "city":       ["city", "town", "municipality"],
    "state":      ["state", "province", "st"],
    "state_full": [
        "state full name", "state full", "full state",
        "state name", "state_full",
    ],
    "zip_code": [
        "zip code", "zip", "postal", "postal code",
        "postcode", "zipcode", "zip_code",
    ],
    "lat": ["latitude", "lat", "y"],
    "lng": ["longitude", "lng", "lon", "long", "x"],

    # ── tesla fields ─────────────────────────────────────────────
    "tesla_site_id": [
        "tesla_site_id", "tesla id", "tesla site id",
        "sc id", "supercharger id",
    ],
    "tesla_name": [
        "tesla name", "supercharger name", "sc name",
        "tesla supercharger", "nearest tesla", "tesla_name",
    ],
    "tesla_street":  ["tesla street", "sc street", "tesla address"],
    "tesla_city":    ["tesla city",   "sc city"],
    "tesla_state":   ["tesla state",  "sc state"],
    "tesla_zip":     ["tesla zip",    "sc zip"],
    "tesla_lat":     ["tesla lat",    "tesla latitude",  "sc lat"],
    "tesla_lng":     ["tesla lng",    "tesla longitude", "sc lon"],

    # ── distance ─────────────────────────────────────────────────
    "distance_miles": [
        "nearest tesla supercharger (mi)",
        "distance",  "miles",  "mi",     "dist",
        "nearest tesla", "nearest distance", "tesla distance",
        "distance_miles", "distance (mi)",
    ],
}


# ══════════════════════════════════════════════════════════════════
#  HELPERS
# ══════════════════════════════════════════════════════════════════

def _norm(s: str) -> str:
    """Lowercase, strip, collapse whitespace."""
    return re.sub(r"\s+", " ", str(s).lower().strip())


def _score(col: str, synonyms: list[str]) -> float:
    """Return [0, 1] similarity between a column name and a synonym list."""
    nc = _norm(col)
    for syn in synonyms:
        ns = _norm(syn)
        if nc == ns:
            return 1.0
        if len(nc) > 2 and (ns in nc or nc in ns):
            return 0.85
    return 0.0


# ══════════════════════════════════════════════════════════════════
#  MAIN ENTRYPOINT
# ══════════════════════════════════════════════════════════════════

def infer_excel_schema(df: pd.DataFrame) -> ExcelSchemaMap:
    """
    Infer column roles from DataFrame column names via fuzzy synonym matching.
    Each DataFrame column is assigned to at most one logical field.
    """
    schema = ExcelSchemaMap()
    cols = list(df.columns)

    # Score every (field, column) pair; track best per field
    best: dict[str, tuple[float, str]] = {}  # field → (score, col_name)
    used_cols: set[str] = set()

    for field_name, synonyms in _SYNONYMS.items():
        for col in cols:
            s = _score(col, synonyms)
            if s > best.get(field_name, (0.0, ""))[0]:
                best[field_name] = (s, col)

    # Assign field → column where score ≥ threshold; avoid reusing columns
    THRESHOLD = 0.85
    # Sort by score descending so higher-confidence fields claim columns first
    for field_name, (score, col) in sorted(
        best.items(), key=lambda x: -x[1][0]
    ):
        if score >= THRESHOLD and col not in used_cols:
            setattr(schema, field_name, col)
            used_cols.add(col)

    # ── Post-process: resolve state vs state_full collision ───────
    if schema.state and schema.state_full and schema.state == schema.state_full:
        # Whichever column has max value length > 3 is the full name
        sv = df[schema.state].dropna().astype(str)
        if sv.str.len().max() > 3:
            schema.state_full = schema.state
            schema.state = None

    return schema
