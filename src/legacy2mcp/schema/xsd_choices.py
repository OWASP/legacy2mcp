"""
xsd:choice support for the SOAP adapter.

A tool's input schema can't say "give exactly one of these": the Anthropic API
rejects `oneOf`, `anyOf` and `allOf` at the top level of a tool's schema. So the
schema lists the elements of every option as optional properties, a sentence
tells the model what to pick (`choice_notes`), and `prepare_arguments` checks
the arguments before zeep gets them. zeep's own checks aren't enough: it sends
the request when a required choice is missing. `input_problems` finds the
options that zeep can't send.

zeep keeps a complex type as a tree of groups (sequences, choices, ...) and
elements. The elements of a group take their arguments from the type that holds
it, except for a group with maxOccurs above 1, which is an argument itself: a
list of objects that zeep names `_value_1`, `_value_2`, ...
"""

from __future__ import annotations

from typing import Any

from zeep.xsd.elements.indicators import Choice, Group, Indicator

# The argument name, or None for a group whose elements are arguments themselves.
Member = tuple[str | None, Any]


class ChoiceError(ValueError):
    """The arguments don't match an xsd:choice."""


class UnsupportedChoiceError(Exception):
    """An xsd:choice that zeep can't reliably send: it drops data in some calls and fails in others."""


def _always_true(value: Any) -> Any:
    """`value`, but true in Python. zeep drops the value of a choice when it's false
    (0, False, "" or an object without fields) and sends the request without it."""
    kind = type(value)
    return type(kind.__name__, (kind,), {"__bool__": lambda self: True})(*([value] if kind is str else []))


def members(parent: Any) -> list[Member]:
    """The elements and groups directly in a complex type or group."""
    if isinstance(parent, Group):
        return [(None, parent.child)]
    found: list[Member] = []
    for name, member in getattr(parent, "elements_nested", None) or []:
        inline = isinstance(member, Indicator) and not member.accepts_multiple
        found.append((None if inline else name, member))
    return found


def arguments_of(parent: Any) -> list[tuple[str, Any]]:
    """Every argument of a complex type or group, with its element or repeated group."""
    found: list[tuple[str, Any]] = []
    for name, item in members(parent):
        found += [(name, item)] if name else arguments_of(item)
    return found


def _names(member: Member) -> set[str]:
    name, item = member
    return {name} if name else {n for n, _ in arguments_of(item)}


def _given(member: Member, values: dict[str, Any]) -> set[str]:
    return {name for name in _names(member) if values.get(name) not in (None, [])}


def _matches(member: Member, given: set[str], chosen: bool = False) -> bool:
    """Whether the argument names in `given` are a complete `member`. zeep marks an
    element that is an option of a choice as optional; `chosen` says it's that option."""
    name, item = member
    if name:
        return name in given or (not chosen and item.is_optional)
    given = given & _names(member)
    if not given and item.min_occurs == 0:
        return True
    if isinstance(item, Choice):
        return any(given <= _names(m) and _matches(m, given, chosen=True) for m in members(item))
    return all(_matches(m, given) for m in members(item))


def _describe(member: Member) -> str:
    name, item = member
    if name:
        return name
    parts = [_describe(m) for m in members(item)]
    if isinstance(item, Choice):
        return "; ".join(parts)
    texts = []
    for part, (sub_name, sub_item) in zip(parts, members(item)):
        if sub_name and sub_item.is_optional:
            part += " (optional)"
        elif isinstance(sub_item, Choice):
            part = f"one of ({part})"
        texts.append(part)
    return " and ".join(texts)


def _rule(choice: Choice) -> str:
    count = "at most" if choice.min_occurs == 0 and not choice.accepts_multiple else "exactly"
    return f"{count} one of: {_describe((None, choice))}"


def choice_notes(parent: Any) -> str:
    """What to pick for each choice in a complex type or repeated group, "" if it has none."""
    if isinstance(parent, Choice):
        return f"Give {_rule(parent)}."
    return " ".join(filter(None, (choice_notes(item) for name, item in members(parent) if not name)))


def _picked_first(option: Member, given: set[str], in_list: bool) -> bool:
    """Whether zeep picks `option` over a later one that is a complete match for `given`.
    One shared element is enough for that, except that in a list, a group needs them all."""
    shared = given & _names(option)
    return bool(shared) and (not in_list or option[0] is not None or shared == given)


def _may_be_unsendable(option: Member, earlier: Member, in_list: bool) -> bool:
    shared = _names(option) & _names(earlier)
    if in_list and earlier[0] is None:
        return any(_matches(option, given, chosen=True) for given in [shared, *({n} for n in shared)] if given)
    return bool(shared)


def input_problems(parent: Any) -> list[str]:
    """Which options of the choices in an input type may not be sendable, and why.
    Raises UnsupportedChoiceError if the operation shouldn't be offered at all."""
    problems: list[str] = []
    seen: set[int] = set()

    def walk(parent: Any, in_list: bool) -> None:
        in_list = in_list or getattr(parent, "accepts_multiple", False)
        options = members(parent) if isinstance(parent, Choice) else []
        for index, option in enumerate(options):
            if option[0] and isinstance(option[1], Indicator):
                raise UnsupportedChoiceError(
                    f"zeep can't reliably send an xsd:choice with a repeated group ({_describe((None, option[1]))}) as an option"
                )
            for earlier in options[:index]:
                if _may_be_unsendable(option, earlier, in_list):
                    shared = ", ".join(sorted(_names(option) & _names(earlier)))
                    problem = (
                        f"the xsd:choice option '{_describe(option)}' may not be sendable: zeep picks "
                        f"the earlier option '{_describe(earlier)}', which also has {shared}"
                    )
                    if problem not in problems:
                        problems.append(problem)
        for _, item in members(parent):
            if isinstance(item, Indicator):
                walk(item, in_list)
            elif (type_ := getattr(item, "type", None)) is not None and id(type_) not in seen:
                seen.add(id(type_))
                walk(type_, False)

    walk(parent, False)
    return problems


def prepare_arguments(parent: Any, values: Any, where: str = "", in_list: bool = False) -> Any:
    """Check the choices in `values`, the arguments for a complex type or repeated group,
    and return the values to give to zeep. Raises ChoiceError if a choice isn't met."""
    if not isinstance(values, dict):
        return values
    return {**values, **_prepare(parent, values, where, in_list)}


def _prepare(
    parent: Any, values: dict[str, Any], where: str, in_list: bool, in_choice: bool = False
) -> dict[str, Any]:
    """`in_choice` skips the check, for the options of a choice that is already checked
    and for an optional group that is left out."""
    parts = members(parent)
    if isinstance(parent, Choice):
        given = _given((None, parent), values)
        # A list item stands for one pick, so an empty one is never right.
        if not in_choice and (not _matches((None, parent), given) or (parent.accepts_multiple and not given)):
            got = ", ".join(sorted(given)) or "none of them"
            raise ChoiceError(f"{f'in {where}, ' if where else ''}give {_rule(parent)}. Got: {got}.")
        in_choice = True
        # Only the picked option is checked further: another one may share an element with it.
        parts = [m for m in parts if given and given <= _names(m) and _matches(m, given, chosen=True)][:1]
        for option in members(parent):
            if not parts or option == parts[0]:
                break
            if _picked_first(option, given, in_list):
                shared = ", ".join(sorted(given & _names(option)))
                raise ChoiceError(f"zeep can't send this option, because an earlier one ({_describe(option)}) also has {shared}.")
    prepared: dict[str, Any] = {}
    for name, item in parts:
        if name is None:
            left_out = not item.min_occurs and not _given((None, item), values)
            prepared.update(_prepare(item, values, where, in_list, in_choice or left_out))
        elif values.get(name) is not None:
            path = f"{where}.{name}" if where else name
            group = isinstance(item, Indicator)
            inner = item if group else getattr(item, "type", None)
            value = values[name]
            if isinstance(value, list):
                prepared[name] = [prepare_arguments(inner, v, f"{path}[{i}]", group) for i, v in enumerate(value)]
            elif isinstance(value, dict):
                value = prepare_arguments(inner, value, path)
                prepared[name] = value if value or not in_choice else _always_true(inner())
            elif in_choice and not value:
                prepared[name] = _always_true(str(value).lower())
        elif isinstance(item, Indicator) and not item.min_occurs:
            prepared[name] = []  # without it, zeep asks for the elements of the optional group
    return prepared
