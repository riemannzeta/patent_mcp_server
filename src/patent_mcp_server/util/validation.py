"""
Input validation models for USPTO Patent MCP Server.

This module provides Pydantic models for validating input parameters
to ensure data integrity and provide clear error messages.
"""

import re
from datetime import date

from pydantic import BaseModel, Field, field_validator
from typing import Optional


# A US patent number as people and databases write it: an optional series
# prefix (D design, RE reissue, PP plant, T defensive publication, H SIR,
# X pre-1836, AI additional improvement), the digits, and an optional kind
# code (B2, S, E, P3, ...). Separators and a leading "US" are stripped
# before matching. PPUBS .pn. queries want prefix + digits and nothing else.
_PATENT_NUMBER_RE = re.compile(r"^(RE|PP|AI|D|T|H|X)?(\d+)([A-Z]\d?)?$")
_SEPARATORS_RE = re.compile(r"[\s,.\-/]+")


class PatentNumberInput(BaseModel):
    """Validation model for patent numbers."""

    patent_number: str = Field(..., min_length=1, description="Patent number")

    @field_validator('patent_number')
    @classmethod
    def validate_patent_number(cls, v: str) -> str:
        """Normalize a patent number to the form PPUBS indexes.

        "US 9,876,543 B2" -> "9876543"; "US-D845123-S" -> "D845123";
        "RE49123" -> "RE49123". Keeping only the digits would turn the
        kind code into an extra digit and a design patent into an
        unrelated 1900s utility patent.
        """
        compact = _SEPARATORS_RE.sub("", str(v).upper())
        if compact.startswith("US"):
            compact = compact[2:]

        match = _PATENT_NUMBER_RE.match(compact)
        if match:
            prefix, digits, _kind = match.groups()
            return f"{prefix or ''}{digits}"

        # Not a recognizable patent number; fall back to the digits alone.
        cleaned = ''.join(c for c in compact if c.isdigit())
        if not cleaned:
            raise ValueError("Patent number must contain at least one digit")
        return cleaned


class ApplicationNumberInput(BaseModel):
    """Validation model for application numbers."""

    app_num: str = Field(..., min_length=1, description="Application number")

    @field_validator('app_num')
    @classmethod
    def validate_app_num(cls, v: str) -> str:
        """Validate and clean application number."""
        # Remove slashes, commas, and spaces
        cleaned = ''.join(c for c in str(v) if c.isdigit())
        if not cleaned:
            raise ValueError("Application number must contain at least one digit")
        if len(cleaned) < 6:
            raise ValueError("Application number must be at least 6 digits")
        return cleaned


class TrademarkSerialInput(BaseModel):
    """Validation model for trademark application serial numbers."""

    serial_number: str = Field(..., min_length=1, description="Trademark serial number")

    @field_validator('serial_number')
    @classmethod
    def validate_serial_number(cls, v: str) -> str:
        """Validate and clean trademark serial number."""
        # Remove slashes, commas, and spaces
        cleaned = ''.join(c for c in str(v) if c.isdigit())
        if not cleaned:
            raise ValueError("Serial number must contain at least one digit")
        if len(cleaned) != 8:
            raise ValueError("Trademark serial number must be exactly 8 digits")
        return cleaned


class TrademarkRegistrationInput(BaseModel):
    """Validation model for trademark registration numbers."""

    registration_number: str = Field(..., min_length=1, description="Trademark registration number")

    @field_validator('registration_number')
    @classmethod
    def validate_registration_number(cls, v: str) -> str:
        """Validate and clean trademark registration number."""
        cleaned = ''.join(c for c in str(v) if c.isdigit())
        if not cleaned:
            raise ValueError("Registration number must contain at least one digit")
        if len(cleaned) > 8:
            raise ValueError("Trademark registration number must be at most 8 digits")
        return cleaned


class SearchQueryInput(BaseModel):
    """Validation model for search queries."""

    query: str = Field(..., min_length=1, description="Search query string")
    start: int = Field(default=0, ge=0, description="Starting position")
    limit: int = Field(default=100, ge=1, le=1000, description="Maximum results")

    @field_validator('query')
    @classmethod
    def validate_query(cls, v: str) -> str:
        """Validate query string."""
        v = v.strip()
        if not v:
            raise ValueError("Query cannot be empty or whitespace only")
        return v


_SAFE_PATH_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class GuidInput(BaseModel):
    """Validation model for document GUIDs."""

    guid: str = Field(..., min_length=1, description="Document GUID")
    source_type: str = Field(..., min_length=1, description="Source type")

    @field_validator('guid')
    @classmethod
    def validate_guid(cls, v: str) -> str:
        """Validate GUID format and reject path-traversal characters."""
        v = v.strip()
        if not v:
            raise ValueError("GUID cannot be empty")
        if ".." in v or not _SAFE_PATH_ID_RE.match(v):
            raise ValueError(
                "GUID must contain only letters, digits, hyphens, underscores, or dots (no path separators)"
            )
        return v

    @field_validator('source_type')
    @classmethod
    def validate_source_type(cls, v: str) -> str:
        """Validate source type."""
        v = v.strip()
        valid_sources = ["USPAT", "US-PGPUB", "USOCR"]
        if v not in valid_sources:
            raise ValueError(f"Source type must be one of: {', '.join(valid_sources)}")
        return v


class PaginationInput(BaseModel):
    """Validation model for pagination parameters."""

    offset: int = Field(default=0, ge=0, description="Number of records to skip")
    limit: int = Field(default=25, ge=1, le=1000, description="Number of records to return")


def validate_patent_number(patent_number: str) -> str:
    """
    Validate and clean a patent number.

    Args:
        patent_number: Raw patent number input

    Returns:
        Cleaned patent number string

    Raises:
        ValueError: If patent number is invalid
    """
    try:
        validated = PatentNumberInput(patent_number=patent_number)
        return validated.patent_number
    except Exception as e:
        raise ValueError(f"Invalid patent number: {str(e)}")


def validate_app_number(app_num: str) -> str:
    """
    Validate and clean an application number.

    Args:
        app_num: Raw application number input

    Returns:
        Cleaned application number string

    Raises:
        ValueError: If application number is invalid
    """
    try:
        validated = ApplicationNumberInput(app_num=app_num)
        return validated.app_num
    except Exception as e:
        raise ValueError(f"Invalid application number: {str(e)}")


def validate_serial_number(serial_number: str) -> str:
    """
    Validate and clean a trademark serial number.

    Args:
        serial_number: Raw serial number input

    Returns:
        Cleaned 8-digit serial number string

    Raises:
        ValueError: If serial number is invalid
    """
    try:
        validated = TrademarkSerialInput(serial_number=serial_number)
        return validated.serial_number
    except Exception as e:
        raise ValueError(f"Invalid trademark serial number: {str(e)}")


def validate_registration_number(registration_number: str) -> str:
    """
    Validate and clean a trademark registration number.

    Args:
        registration_number: Raw registration number input

    Returns:
        Cleaned registration number string

    Raises:
        ValueError: If registration number is invalid
    """
    try:
        validated = TrademarkRegistrationInput(registration_number=registration_number)
        return validated.registration_number
    except Exception as e:
        raise ValueError(f"Invalid trademark registration number: {str(e)}")


_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def lucene_quote(value: str) -> str:
    r"""Quote a value for an ODP Lucene ``q`` string.

    Escapes embedded backslashes and double quotes, so a value containing
    ``"`` or ``\`` cannot end the phrase early and inject Lucene tokens.
    """
    escaped = str(value).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def validate_iso_date(value: str) -> str:
    """Check a YYYY-MM-DD date before it goes into a Lucene range clause.

    Raises:
        ValueError: If the value is not a valid calendar date in YYYY-MM-DD form
    """
    value = str(value).strip()
    if not _ISO_DATE_RE.match(value):
        raise ValueError(f"Invalid date {value!r}: use YYYY-MM-DD")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"Invalid calendar date {value!r}") from None
    return value


def validate_guid(guid: str, source_type: str) -> tuple[str, str]:
    """Validate a PPUBS document GUID and source type.

    Raises:
        ValueError: If guid contains path-traversal characters or source_type is invalid
    """
    try:
        validated = GuidInput(guid=guid, source_type=source_type)
        return validated.guid, validated.source_type
    except Exception as e:
        raise ValueError(f"Invalid document identifier: {str(e)}")


def validate_product_id(product_id: str) -> str:
    """Validate an ODP bulk dataset product identifier for URL path safety.

    Raises:
        ValueError: If product_id is empty or contains path separators / traversal
    """
    cleaned = str(product_id).strip()
    if not cleaned or ".." in cleaned or not _SAFE_PATH_ID_RE.match(cleaned):
        raise ValueError(
            f"Invalid product_id {product_id!r}: must contain only letters, digits, "
            "hyphens, underscores, or dots"
        )
    return cleaned
