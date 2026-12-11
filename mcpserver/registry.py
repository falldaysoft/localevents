"""The tools an agent may call, and who may call each.

A tool declares its name, the JSON schema of its arguments, the token scope
it needs and a handler. `tools_for` is the single answer to "what may this
token do": `tools/list` shows exactly that set and `tools/call` checks it
again, so a tool hidden from a list is also refused when called by name.

Handlers return plain data. A problem the agent can do something about — a
listing that did not validate, a quota, a submission that has moved on — is a
`ToolError`, which goes back as a tool result marked `isError` so the model
reads it and corrects itself. Only a malformed call is a protocol error.
"""

from dataclasses import dataclass, field

from accounts.models import ApiToken


class ToolError(Exception):
    def __init__(self, message, **detail):
        super().__init__(message)
        self.message = message
        self.detail = detail


class BadArguments(Exception):
    """The call does not match the tool's schema: a protocol error."""


@dataclass(frozen=True)
class Context:
    user: object
    token: ApiToken


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    handler: object
    scope: str = ApiToken.SUBMIT
    properties: dict = field(default_factory=dict)
    required: tuple = ()
    read_only: bool = False
    # Beyond scope: the caller's owner must be a moderator. For the tools
    # that put a listing in front of moderators with no person confirming it.
    moderators_only: bool = False

    @property
    def input_schema(self):
        schema = {
            "type": "object",
            "properties": self.properties,
            "additionalProperties": False,
        }
        if self.required:
            schema["required"] = list(self.required)
        return schema

    def describe(self):
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.input_schema,
            "annotations": {
                "readOnlyHint": self.read_only,
                "destructiveHint": False,
                "openWorldHint": False,
            },
        }

    def allows(self, token):
        if not token.can(self.scope):
            return False
        return token.user.is_moderator or not self.moderators_only

    def check(self, arguments):
        """Refuse arguments the schema does not describe.

        Top level only: names, presence and JSON type. What a listing may
        contain is the form's business, and it answers with field-keyed
        errors an agent can act on, which a schema failure cannot.
        """
        if not isinstance(arguments, dict):
            raise BadArguments("'arguments' must be an object.")
        unknown = sorted(set(arguments) - set(self.properties))
        if unknown:
            raise BadArguments(
                f"Unknown argument for {self.name}: {', '.join(unknown)}. "
                f"It takes: {', '.join(self.properties) or 'nothing'}."
            )
        missing = [name for name in self.required if arguments.get(name) is None]
        if missing:
            raise BadArguments(f"{self.name} needs: {', '.join(missing)}.")
        for name, value in arguments.items():
            expected = self.properties[name].get("type")
            if value is not None and expected and not _is(value, expected):
                raise BadArguments(f"'{name}' must be {_article(expected)}.")


_TYPES = {
    "string": str,
    "integer": int,
    "boolean": bool,
    "array": list,
    "object": dict,
}


def _is(value, expected):
    # bool is an int in Python, and a tool asking for an id must not take True.
    if expected == "integer" and isinstance(value, bool):
        return False
    return isinstance(value, _TYPES[expected])


def _article(name):
    return f"an {name}" if name[0] in "aeio" else f"a {name}"


_REGISTRY = {}


def tool(name, title, description, **options):
    def register(handler):
        if name in _REGISTRY:
            raise ValueError(f"Two tools are named {name}")
        _REGISTRY[name] = Tool(
            name=name, title=title, description=" ".join(description.split()),
            handler=handler, **options,
        )
        return handler

    return register


def all_tools():
    from . import tools  # noqa: F401  (registers on import)

    return list(_REGISTRY.values())


def tools_for(token):
    return [t for t in all_tools() if t.allows(token)]


def find(token, name):
    """The tool, if this token may call it. None covers both other cases:
    a caller learns nothing from a refusal about tools it cannot see."""
    for candidate in tools_for(token):
        if candidate.name == name:
            return candidate
    return None
