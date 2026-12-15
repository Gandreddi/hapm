"""A small C# code model built with tree-sitter: classes, members, calls and catches with exact lines.

It needs no SDK, no build and no packages, so it works on .NET Core and on legacy .NET Framework projects.
Types come from declarations in the same file; Roslyn can refine them (hapm_archnfr.roslyn).
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass, field

import tree_sitter_c_sharp
from tree_sitter import Language, Node, Parser

__all__ = [
    "Arg", "Call", "Class", "CsFile", "Member", "Node", "ancestor", "base_type", "end_of", "line_of", "parse_file",
    "string_value", "text_of", "walk",
]  # fmt: skip

LANGUAGE = Language(tree_sitter_c_sharp.language())
MEMBERS = ("method_declaration", "constructor_declaration", "property_declaration")
CLASSES = ("class_declaration", "record_declaration", "struct_declaration", "interface_declaration")
STRINGS = ("string_literal", "verbatim_string_literal", "raw_string_literal")


def parse(text: str) -> Node:
    return Parser(LANGUAGE).parse(text.encode("utf-8")).root_node


def text_of(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None and node.text else ""


def line_of(node: Node) -> int:
    return int(node.start_point[0]) + 1


def end_of(node: Node) -> int:
    return int(node.end_point[0]) + 1


def walk(node: Node) -> Iterator[Node]:
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def ancestor(node: Node, types: tuple[str, ...]) -> Node | None:
    current = node.parent
    while current is not None and current.type not in types:
        current = current.parent
    return current


def base_type(name: str) -> str:
    """'System.Net.Http.HttpClient?' -> 'HttpClient'; 'ILogger<X>' -> 'ILogger'."""
    return re.sub(r"[?\[\]]", "", name.split("<", 1)[0]).split(".")[-1].strip()


def string_value(node: Node | None) -> str | None:
    """Literal and interpolated strings; holes become {Name}, matching Sentinel's URL templates."""
    if node is None:
        return None
    if node.type in STRINGS:
        return text_of(node).lstrip("@").strip('"')
    if node.type == "interpolated_string_expression":
        raw = text_of(node).lstrip("$@").strip('"')
        return re.sub(r"\{([^{}]+)\}", lambda m: "{" + re.sub(r"\W+", "_", m.group(1)).strip("_") + "}", raw)
    return None


@dataclass
class Arg:
    name: str | None
    node: Node


@dataclass
class Call:
    receiver: str  # text before the last dot, '' for a plain call
    name: str
    type_args: list[str]
    args: list[Arg]
    line: int
    node: Node

    def arg(self, index: int, name: str | None = None) -> Node | None:
        if name:
            for a in self.args:
                if a.name == name:
                    return a.node
        positional = [a for a in self.args if a.name is None]
        return positional[index].node if index < len(positional) else None


@dataclass
class Member:
    cls: str
    name: str
    line: int
    end: int
    node: Node
    attributes: list[tuple[str, list[str]]] = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)
    types: dict[str, str] = field(default_factory=dict)  # parameter and local names -> type

    @property
    def symbol(self) -> str:
        return f"{self.cls}.{self.name}"


@dataclass
class Class:
    name: str
    kind: str
    line: int
    end: int
    bases: list[str] = field(default_factory=list)
    attributes: list[tuple[str, list[str]]] = field(default_factory=list)
    fields: dict[str, str] = field(default_factory=dict)  # fields, properties, primary constructor parameters
    members: list[Member] = field(default_factory=list)


@dataclass
class CsFile:
    path: str
    root: Node
    classes: list[Class] = field(default_factory=list)
    constants: dict[str, str] = field(default_factory=dict)
    usings: list[str] = field(default_factory=list)
    top_level: Member | None = None

    def members(self) -> Iterator[tuple[Class | None, Member]]:
        for cls in self.classes:
            for member in cls.members:
                yield cls, member
        if self.top_level:
            yield None, self.top_level


def read_call(node: Node) -> Call:
    fn = node.child_by_field_name("function")
    receiver, target = "", fn
    if fn is not None and fn.type == "member_access_expression":
        receiver, target = text_of(fn.child_by_field_name("expression")), fn.child_by_field_name("name")
    elif fn is not None and fn.type == "conditional_access_expression":
        receiver = text_of(fn.named_children[0])
        binding = next((c for c in walk(fn) if c.type == "member_binding_expression"), None)
        target = binding.child_by_field_name("name") if binding else fn
    type_args: list[str] = []
    name = text_of(target)
    if target is not None and target.type == "generic_name":
        name = text_of(target.named_children[0])
        lists = [c for c in target.named_children if c.type == "type_argument_list"]
        type_args = [text_of(t) for c in lists for t in c.named_children]
    args = []
    arg_list = node.child_by_field_name("arguments")
    for a in arg_list.named_children if arg_list else []:
        if a.type == "argument" and a.named_children:
            label = a.child_by_field_name("name")
            args.append(Arg(text_of(label) if label else None, a.named_children[-1]))
    return Call(receiver, name, type_args, args, line_of(target if target is not None else node), node)


def _attributes(node: Node) -> list[tuple[str, list[str]]]:
    out = []
    for lst in (c for c in node.children if c.type == "attribute_list"):
        for attr in (c for c in lst.named_children if c.type == "attribute"):
            values = []
            for part in walk(attr):
                if part.type == "attribute_argument" and part.named_children:
                    literal = string_value(part.named_children[-1])
                    values.append(literal if literal is not None else text_of(part))
            out.append((text_of(attr.child_by_field_name("name")).split(".")[-1], values))
    return out


def _parameters(node: Node) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in node.named_children:
        if p.type == "parameter":
            kind, name = p.child_by_field_name("type"), p.child_by_field_name("name")
            if kind and name:
                out[text_of(name)] = base_type(text_of(kind))
    return out


def _declared(node: Node) -> Iterator[tuple[str, str, Node]]:
    """(name, type, declarator) of a variable_declaration; `var x = new T()` resolves to T."""
    kind = node.child_by_field_name("type")
    for d in (c for c in node.named_children if c.type == "variable_declarator"):
        type_name = text_of(kind)
        if type_name == "var":
            made = next((c for c in d.named_children if c.type == "object_creation_expression"), None)
            type_name = text_of(made.child_by_field_name("type")) if made else "var"
        yield text_of(d.child_by_field_name("name")), base_type(type_name), d


def _member(node: Node, cls: str, name: str) -> Member:
    named = node.child_by_field_name("name")  # evidence is the declaration itself, not its attributes
    member = Member(cls, name, line_of(named or node), end_of(node), node, _attributes(node))
    for child in walk(node):
        if child.type == "invocation_expression":
            member.calls.append(read_call(child))
        elif child.type == "parameter_list":
            member.types.update(_parameters(child))
        elif child.type == "variable_declaration":
            member.types.update({n: t for n, t, _ in _declared(child) if t != "var"})
    member.calls.sort(key=lambda c: (c.line, c.node.end_byte))
    return member


def _class(node: Node, out: CsFile) -> Class:
    named = node.child_by_field_name("name")
    name = text_of(named)
    cls = Class(name, node.type.split("_")[0], line_of(named or node), end_of(node), attributes=_attributes(node))
    for child in node.children:
        if child.type == "base_list":
            cls.bases = [text_of(b) for b in child.named_children if b.type != "argument_list"]
        elif child.type == "parameter_list":
            cls.fields.update(_parameters(child))
    body = next((c for c in node.children if c.type == "declaration_list"), None)
    for item in body.named_children if body else []:
        if item.type == "field_declaration":
            decl = next((c for c in item.named_children if c.type == "variable_declaration"), None)
            for var, kind, declarator in _declared(decl) if decl else []:
                cls.fields[var] = kind
                literal = string_value(declarator.named_children[-1])
                if literal is not None:
                    out.constants[var] = literal
        elif item.type in MEMBERS:
            member_name = text_of(item.child_by_field_name("name"))
            if item.type == "property_declaration":
                cls.fields[member_name] = text_of(item.child_by_field_name("type"))
            cls.members.append(_member(item, name, member_name))
    return cls


def parse_file(path: str, text: str) -> CsFile:
    root = parse(text)
    out = CsFile(path, root)
    top: list[Node] = []
    for node in walk(root):
        if node.type == "using_directive" and node.named_children:
            out.usings.append(text_of(node.named_children[-1]))
        elif node.type in CLASSES:
            out.classes.append(_class(node, out))
        elif node.type == "global_statement":
            top.append(node)
    if top:
        merged = Member("Program", "Main", line_of(top[0]), end_of(top[-1]), root)
        for statement in top:
            part = _member(statement, "Program", "Main")
            merged.calls += part.calls
            merged.types.update(part.types)
        out.top_level = merged
    return out
