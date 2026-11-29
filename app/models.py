"""Pydantic request models for the offline delivery ledger API."""

from __future__ import annotations

from datetime import date
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

CodeStr = Annotated[str, Field(min_length=1, max_length=64)]
TypeStr = Annotated[str, Field(min_length=1, max_length=64)]


def _clean(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("must not be blank")
    return cleaned


class BondLotCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: CodeStr
    bond_type: TypeStr
    lots: StrictInt = Field(gt=0)
    earliest_delivery_date: date

    @field_validator("code", "bond_type")
    @classmethod
    def clean_text(cls, value: str) -> str:
        return _clean(value)


class BondLotEarliestDateUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    earliest_delivery_date: date


class DeliveryBatchCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: CodeStr
    delivery_date: date
    required_lots: StrictInt = Field(gt=0)
    costs_cents_per_lot: dict[TypeStr, StrictInt] = Field(min_length=1)

    @field_validator("code")
    @classmethod
    def clean_code(cls, value: str) -> str:
        return _clean(value)

    @field_validator("costs_cents_per_lot")
    @classmethod
    def clean_costs(cls, value: dict[str, int]) -> dict[str, int]:
        cleaned: dict[str, int] = {}
        for key, cost in value.items():
            bond_type = _clean(key)
            if bond_type in cleaned:
                raise ValueError(f"duplicate bond type after trimming: {bond_type}")
            cleaned[bond_type] = cost
        if not cleaned:
            raise ValueError("at least one eligible bond type is required")
        return cleaned


class PledgeRegistrationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pledge_no: CodeStr
    bond_lot_code: CodeStr
    lots: StrictInt = Field(gt=0)

    @field_validator("pledge_no", "bond_lot_code")
    @classmethod
    def clean_text(cls, value: str) -> str:
        return _clean(value)


class PledgeReleaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pledge_no: CodeStr

    @field_validator("pledge_no")
    @classmethod
    def clean_text(cls, value: str) -> str:
        return _clean(value)


class ConfirmationAllocation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bond_lot_code: CodeStr
    lots: StrictInt = Field(gt=0)

    @field_validator("bond_lot_code")
    @classmethod
    def clean_code(cls, value: str) -> str:
        return _clean(value)


class ConfirmationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_code: CodeStr
    allocations: list[ConfirmationAllocation] = Field(min_length=1)
    trial_id: CodeStr | None = None
    request_id: CodeStr | None = None

    @field_validator("batch_code")
    @classmethod
    def clean_batch_code(cls, value: str) -> str:
        return _clean(value)

    @field_validator("allocations")
    @classmethod
    def unique_codes(
        cls, value: list[ConfirmationAllocation]
    ) -> list[ConfirmationAllocation]:
        seen: set[str] = set()
        for item in value:
            if item.bond_lot_code in seen:
                raise ValueError(f"duplicate bond lot code: {item.bond_lot_code}")
            seen.add(item.bond_lot_code)
        return value
