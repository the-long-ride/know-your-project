from typing import Literal

from pydantic import BaseModel, Field

EnvironmentMode = Literal["release", "head"]


class Environment(BaseModel):
    """A deployment environment and how its knowledge is anchored in time.

    `release` mode answers as of the newest release tag contained in `ref`,
    so PROD keeps reporting the shipped release even after main moves on.
    `head` mode answers from the current tip of `ref`, which is what a
    development environment tracking every commit needs.
    """

    # The name is interpolated into a Graphiti group id, which is the
    # partition the database itself filters on. Restricting it to an
    # identifier keeps a configured value from forging another partition's
    # id (e.g. a name containing the "::" separator).
    name: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    ref: str = Field(min_length=1, pattern=r"^refs/")
    mode: EnvironmentMode


def branch_scope(ref: str) -> str:
    return f"branch:{ref}"
