from typing import Annotated
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    field_validator,
    model_validator,
)

from barberopt.auth.models import Role
from barberopt.auth.security import validate_new_password

Email = Annotated[
    str,
    StringConstraints(
        min_length=3,
        max_length=254,
        pattern=r"^[^@\s]+@[^@\s]+$",
        strip_whitespace=True,
        to_lower=True,
    ),
]


class LoginInput(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    email: Email
    password: SecretStr

    @field_validator("password")
    @classmethod
    def validate_password(cls, value: SecretStr) -> SecretStr:
        if not 1 <= len(value.get_secret_value()) <= 256:
            raise ValueError("invalid password length")
        return value


class AccountCreate(LoginInput):
    role: Role
    employee_id: UUID | None = None
    branch_ids: list[UUID] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def validate_role(self) -> "AccountCreate":
        validate_new_password(self.password.get_secret_value())
        if self.role == Role.OWNER:
            raise ValueError("owners are provisioned separately")
        if (self.role == Role.MASTER) != (self.employee_id is not None):
            raise ValueError("a master account must reference an employee")
        if self.role != Role.ADMIN and self.branch_ids:
            raise ValueError("branch grants are for administrators")
        return self


class AccountView(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    email: str
    role: Role
    employee_id: UUID | None
    organization_id: UUID
