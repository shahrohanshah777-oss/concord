"""Prompts live in versioned files next to this module, never in code.

A file starts with `version: N`, then a `=== system` and a `=== user` section. The user section is a
`string.Template`, so `$name` marks what is filled in and braces need no escaping.

Recordings of answers are keyed by a hash of the whole file as well as its version. Changing a
prompt without recording new answers therefore fails loudly instead of replaying stale ones.
"""

import hashlib
import re
from dataclasses import dataclass
from importlib.resources import files
from string import Template

_FORMAT = re.compile(r"\Aversion: (\d+)\n+=== system\n(.*?)\n=== user\n(.*)\Z", re.DOTALL)


@dataclass(frozen=True)
class Prompt:
    name: str
    version: int
    system: str
    user: Template
    digest: str  # of the whole file

    @property
    def id(self) -> str:
        return f"{self.name}@v{self.version}"

    def messages(self, **values: str) -> list[dict[str, str]]:
        """Raises KeyError if a value is missing. Values are inserted as they are, unquoted."""
        return [
            {"role": "system", "content": self.system},
            {"role": "user", "content": self.user.substitute(values)},
        ]


def load_prompt(name: str) -> Prompt:
    text = files(__package__).joinpath(f"{name}.md").read_text(encoding="utf-8")
    found = _FORMAT.match(text)
    if found is None:
        raise ValueError(f"prompt {name} doesn't have the expected sections")
    version, system, user = found.groups()
    digest = hashlib.sha256(text.encode()).hexdigest()
    return Prompt(name, int(version), system.strip(), Template(user.strip()), digest)
