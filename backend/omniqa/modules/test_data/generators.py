"""Made-up values. The same seed, name, row and field always give the same value, also on another machine."""

import random
import uuid
from datetime import date, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_FIRST = "Ada Ben Carla Daniel Elif Farid Grace Hugo Ines Jonas Kaito Lena Maya Noah Olga Priya Quinn Rosa Sami Tomas Uma Viktor Wen Yara".split()
_LAST = "Almeida Becker Castillo Dubois Eriksen Fischer Garcia Haddad Ivanov Jansen Kowalski Larsen Moreau Novak Okafor Patel Rossi Sato Tanaka Weber".split()
_WORD = "amber basic cedar delta early fresh green harbor inner jolly kind lemon maple north open plain quiet river solid table urban velvet white yellow".split()
_STREET = "Main Oak River Station Garden Church Mill Park Lake Hill".split()
_CITY = "Riverton Lakeside Northfield Milltown Eastbrook Hillview Oakdale Westport".split()
_COMPANY = ("Ltd", "GmbH", "Inc", "Group", "Studio")

Kind = Literal["first_name", "last_name", "full_name", "email", "phone", "company", "street", "city", "postcode", "word", "sentence",
               "password", "integer", "decimal", "date", "boolean", "uuid", "choice", "pattern", "row"]


class Generate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Kind
    min: float | None = Field(None, description="integer and decimal: smallest value. date: days from 2026-01-01")
    max: float | None = None
    digits: int = Field(2, ge=0, le=6, description="decimal: digits after the point")
    options: list[str | int | float | bool] = Field([], max_length=200, description="choice")
    pattern: str = Field("", max_length=100, description="pattern: # is a digit, ? is a letter, anything else stays")

    @model_validator(mode="after")
    def _complete(self):
        if self.kind == "choice" and not self.options:
            raise ValueError("choice needs options")
        if self.kind == "pattern" and not self.pattern:
            raise ValueError("pattern needs a pattern")
        low, high = self.limits()
        if low > high:
            raise ValueError("min is larger than max")
        return self

    def limits(self) -> tuple[float, float]:
        low, high = {"integer": (1, 1000), "decimal": (0, 1000), "date": (0, 364)}.get(self.kind, (0, 0))
        low = self.min if self.min is not None else low
        return low, self.max if self.max is not None else max(high, low)


def generate(g: Generate, *, seed: int, name: str, row: int, field: str) -> Any:
    r = random.Random(f"{seed}:{name}:{row}:{field}")  # noqa: S311 - it has to be repeatable, not secret
    # Names of one row belong together: the e-mail address uses the same first and last name.
    person = random.Random(f"{seed}:{name}:{row}:person")  # noqa: S311
    first, last = person.choice(_FIRST), person.choice(_LAST)
    low, high = g.limits()
    match g.kind:
        case "first_name":
            return first
        case "last_name":
            return last
        case "full_name":
            return f"{first} {last}"
        case "email":  # example.com belongs to nobody, so no message can reach a person
            return f"{first}.{last}.{row}{person.randrange(1000):03}@example.com".lower()
        case "phone":  # 555-0100 to 555-0199 are kept free for made-up numbers
            return f"+1 202 555 01{r.randrange(100):02}"
        case "company":
            return f"{r.choice(_WORD).title()} {r.choice(_WORD).title()} {r.choice(_COMPANY)}"
        case "street":
            return f"{r.randrange(1, 200)} {r.choice(_STREET)} Street"
        case "city":
            return r.choice(_CITY)
        case "postcode":
            return f"{r.randrange(100000):05}"
        case "word":
            return r.choice(_WORD)
        case "sentence":
            return " ".join(r.choice(_WORD) for _ in range(r.randrange(5, 10))).capitalize() + "."
        case "password":
            return f"Test-{r.choice(_WORD)}-{r.randrange(1000, 10000)}!"
        case "integer":
            return r.randint(int(low), int(high))
        case "decimal":
            return round(r.uniform(low, high), g.digits)
        case "date":
            return (date(2026, 1, 1) + timedelta(days=r.randint(int(low), int(high)))).isoformat()
        case "boolean":
            return r.random() < 0.5
        case "uuid":
            return str(uuid.UUID(int=r.getrandbits(128), version=4))
        case "choice":
            return r.choice(g.options)
        case "pattern":
            return "".join(str(r.randrange(10)) if c == "#" else r.choice("ABCDEFGHJKLMNPQRSTUVWXYZ") if c == "?" else c for c in g.pattern)
        case _:
            return row + 1
