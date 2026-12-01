"""Collector proof that a started Coder invocation never launched its model.

Every Coder adapter seals the continuation capture start immediately before the
first model call or native process. A delivery invocation start with no capture
start, no capture stop, no interruption receipt, no route result, no invocation
outcome and no accepted output therefore proves the model never ran. The proof
grants nothing by itself; an engineering operator decides the exact retry.
"""

from __future__ import annotations

from typing import Annotated, Self

from pydantic import Field, StrictInt, model_validator

from ai_software_engineer.domain.delivery_disposition import DispositionSha256
from ai_software_engineer.domain.identity import RunId
from ai_software_engineer.domain.model import DomainModel, NonEmptyStr
from ai_software_engineer.domain.task import TaskId


class UninvokedCoderEvidence(DomainModel):
    task_id: TaskId
    work_item_id: NonEmptyStr
    run_id: RunId
    invocation_start_sha256: DispositionSha256
    attempt: Annotated[StrictInt, Field(ge=1)]
    checkpoint_sequence: Annotated[StrictInt, Field(ge=0)]
    source_revision: NonEmptyStr
    parent_work_item_id: NonEmptyStr | None = None
    admission_sha256: DispositionSha256 | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    interrupted_run_id: RunId | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_admission_pair(self) -> Self:
        if (self.admission_sha256 is None) != (self.interrupted_run_id is None):
            raise ValueError("an admission retirement needs both its digest and interrupted Run")
        return self
