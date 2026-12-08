"""Configured authorization bounds, not provider invoices or automatic pricing."""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class BudgetGateError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class ModelSpendAllowance(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    operation: Literal['generate_content', 'embed_content']
    input_rate_micro_usd_per_million: int = Field(gt=0, le=10**12)
    output_rate_micro_usd_per_million: int = Field(ge=0, le=10**12)
    max_input_tokens: int = Field(gt=0, le=1_048_576)
    max_output_tokens: int = Field(ge=0, le=32768)
    max_request_bytes: int = Field(gt=0, le=20 * 1024**2, description='UTF-8 text plus decoded image bytes; not an HTTP wire-size guarantee')
    valid_until: datetime = Field(strict=False)
    pricing_source: str = Field(min_length=8, max_length=2048)

    @model_validator(mode='after')
    def validate_bounds(self):
        if not self.valid_until.tzinfo or not self.pricing_source.startswith('https://'):
            raise ValueError('An aware expiry and HTTPS pricing reference are required')
        if self.operation == 'generate_content' and (not self.max_output_tokens or not self.output_rate_micro_usd_per_million):
            raise ValueError('Generation requires positive output bounds and rates')
        if self.operation == 'embed_content' and (self.max_output_tokens or self.output_rate_micro_usd_per_million):
            raise ValueError('Embedding has no generated-output allowance')
        return self

    def estimate(self, input_tokens, output_tokens=0):
        return (input_tokens * self.input_rate_micro_usd_per_million
                + output_tokens * self.output_rate_micro_usd_per_million + 999_999) // 1_000_000

    @property
    def reservation_micro_usd(self):
        return self.estimate(self.max_input_tokens, self.max_output_tokens)
