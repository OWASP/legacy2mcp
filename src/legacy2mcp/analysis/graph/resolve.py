"""
Cross-module name resolution shared by the pipeline and the graph builder.

Analyzers record calls the way they were written, qualified through the
file's imports -- `shop.services.payments.charge_card` (Python) or
`src/services/payments.chargeCard` (JS). This turns such a name back into a
function key (`<file>::<qualname>`) when it points into the scanned repo,
and returns None for anything external (a package, a builtin) or ambiguous.
"""

from __future__ import annotations

from legacy2mcp.analysis.model import Class, Function, Module

_ASYNC_SUFFIXES = (".delay", ".apply_async", ".send_task")


class Resolver:
    def __init__(self, modules: list[Module]):
        self.modules = modules
        self.modules_by_path = {m.path: m for m in modules}
        self.plsql_functions: dict[str, list[str]] = {}
        self.fortran_modules: dict[str, str] = {}
        self.fortran_functions: dict[str, str] = {}
        self.tsql_functions: dict[str, list[str]] = {}
        self.elixir_by_base: dict[str, list[tuple[str, str, int]]] = {}
        # Scala: `OrderRepository.insert` -> every file::qualname that declares
        # it. Scala names no file in a wildcard import (`import models._`), so
        # a call is qualified by the type the receiver was declared with and
        # resolved here instead.
        self.scala_by_type: dict[str, list[str]] = {}
        # VB.NET: `PaymentGateway.Refund` -> every file::qualname declaring it.
        # VB projects have no imports in the file header, so calls are resolved
        # through the type read off the receiver (field/parameter) instead.
        self.vbnet_by_type: dict[str, list[str]] = {}
        self.abl_by_name: dict[str, list[str]] = {}
        self.go_by_type: dict[str, list[str]] = {}
        self.by_name: dict[str, Module] = {}
        self.java_classes: dict[tuple[str, str, str], str] = {}  # folder or "*", package, class -> file
        self.functions: dict[str, tuple[Module, Function]] = {}
        self.classes: dict[str, tuple[Module, Class]] = {}
        for m in modules:
            for alias in self._aliases(m):
                self.by_name.setdefault(alias, m)
            for f in m.functions:
                self.functions[f"{m.path}::{f.qualname}"] = (m, f)
                if m.language == "go" and "." in f.qualname:
                    self.go_by_type.setdefault(f.qualname, []).append(f"{m.path}::{f.qualname}")
                if m.language == "plsql":
                    self.plsql_functions.setdefault(
                        f.qualname, []
                    ).append(f"{m.path}::{f.qualname}")
                if m.language == "fortran":
                    # Fortran names are case-insensitive; keep the source
                    # spelling for display and index lowercase keys for lookup.
                    key = f"{m.path}::{f.qualname}"
                    self.fortran_functions[key.lower()] = key
                    # Module procedures are qualified by their module unit
                    # name, which can differ from the file stem.
                    if "." in f.qualname:
                        unit = f.qualname.split(".", 1)[0]
                        self.fortran_modules.setdefault(unit.lower(), m.path)
                    if m.name:
                        self.fortran_modules.setdefault(m.name.lower(), m.path)
                if m.language == "tsql":
                    self.tsql_functions.setdefault(
                        self._tsql_key(f.qualname), []
                    ).append(f"{m.path}::{f.qualname}")
                if m.language == "elixir":
                    # `Mod.fun/2` is filed under `Mod.fun`, so a call resolves
                    # by one lookup instead of a scan of every function.
                    head, sep, arity = f.qualname.rpartition("/")
                    base = head if sep and arity.isdigit() else f.qualname
                    self.elixir_by_base.setdefault(base, []).append(
                        (f"{m.path}::{f.qualname}", f.qualname, len(f.params))
                    )
            for c in m.classes:
                self.classes[f"{m.path}::{c.name}"] = (m, c)
                if m.language == "java":
                    package, _, main = m.name.rpartition(".")
                    for folder in (m.path.rpartition("/")[0], "*"):
                        if c.name == main and folder != "*":
                            self.java_classes[folder, package, main] = m.path
                        self.java_classes.setdefault((folder, package, c.name), m.path)
                if m.language == "scala":
                    for method in c.methods:
                        self.scala_by_type.setdefault(f"{c.name}.{method}", []).append(
                            f"{m.path}::{c.name}.{method}"
                        )
            if m.language == "abl":
                for f in m.functions:
                    key = f"{m.path}::{f.qualname}"
                    self.abl_by_name.setdefault(f.qualname.lower(), []).append(key)
            if m.language == "vbnet":
                for f in m.functions:
                    key = f"{m.path}::{f.qualname}"
                    full = f.qualname.lower()
                    self.vbnet_by_type.setdefault(full, []).append(key)
                    if "." in f.qualname:
                        cls, _, method = f.qualname.rpartition(".")
                        short_cls = cls.rsplit(".", 1)[-1]
                        short = f"{short_cls}.{method}".lower()
                        if short != full:
                            self.vbnet_by_type.setdefault(short, []).append(key)

    @staticmethod
    def _aliases(m: Module) -> list[str]:
        names = [m.name] if m.name else []
        if m.language != "python" and m.name:
            if m.name.endswith("/index"):
                names.append(m.name[: -len("/index")])
        return names

    def module(self, spec: str) -> Module | None:
        """A module by name, trying JS path aliases (`@/x`, `~/x`)."""
        found = self.by_name.get(spec)
        if found is not None:
            return found
        if self.fortran_modules:
            path = self.fortran_modules.get(spec.lower())
            if path is not None:
                return self.modules_by_path.get(path)
        for prefix in ("@/", "~/"):
            if spec.startswith(prefix):
                rest = spec[len(prefix) :]
                for candidate in (rest, f"src/{rest}"):
                    if candidate in self.by_name:
                        return self.by_name[candidate]
        return None

    def split(self, qualified: str) -> tuple[Module, str] | None:
        """Longest module prefix of `qualified`, plus the remaining attribute path."""
        whole = self.module(qualified)
        if whole is not None:
            return whole, ""
        parts = qualified.split(".")
        for i in range(len(parts) - 1, 0, -1):
            mod = self.module(".".join(parts[:i]))
            if mod is not None:
                return mod, ".".join(parts[i:])
        return None

    def _in_module(self, mod: Module, attr: str) -> str | None:
        if not attr:
            attr = "default"
        head, _, rest = attr.partition(".")
        local = mod.exports.get(head, head) if mod.exports else head
        if mod.language != "python" and head == "default" and "default" not in mod.exports:
            return None
        qualname = f"{local}.{rest}" if rest else local
        key = f"{mod.path}::{qualname}"
        if key in self.functions:
            return key
        if mod.language == "elixir" and mod.name:
            key = f"{mod.path}::{mod.name}.{qualname}"
            if key in self.functions:
                return key
        return None

    @staticmethod
    def _tsql_key(name: str, schema: str = "dbo") -> str:
        """T-SQL names ignore case, and one without a schema is in `dbo`."""
        return (name if "." in name else f"{schema}.{name}").lower()

    def _tsql_function(self, name: str, caller_module: Module, caller_qualname: str) -> str | None:
        """An unqualified name is looked up in the caller's schema, then in `dbo`."""
        names = [self._tsql_key(name)]
        if "." not in name and "." in caller_qualname:
            names.insert(0, self._tsql_key(name, caller_qualname.partition(".")[0]))
        elif name.count(".") == 2:  # `Payroll..usp_Run`: files don't say which database they are for
            _, schema, procedure = name.split(".")
            names.append(self._tsql_key(procedure, schema or "dbo"))
        for key in names:
            matches = self.tsql_functions.get(key, [])
            local = [m for m in matches if m.startswith(f"{caller_module.path}::")]
            if matches:
                matches = local or matches
                return matches[0] if len(matches) == 1 else None
        return None

    def function(
        self, name: str, caller_module: Module | None = None, caller_qualname: str = ""
    ) -> str | None:
        """Resolve a call name to `<file>::<qualname>`, or None."""
        if "::" in name:
            # An exact registered key: its file or function name may hold `()` or `[]`.
            if name in self.functions:
                return name
            if "/" in name or "." not in name:
                return None
            # A Ruby constant path (`Admin::OrdersController.index`) carries no
            # file part, so it falls through to the normal resolution below.
        if "()" in name or "[]" in name:
            return None
        if caller_module is not None and caller_module.language == "fortran":
            return self._fortran_function(name, caller_module, caller_qualname)
        if name.startswith("plsql:"):
            matches = self.plsql_functions.get(name[6:], [])
            return matches[0] if len(matches) == 1 else None

        if caller_module is not None and caller_module.language == "plsql":
            if "." not in name and "." in caller_qualname:
                package = caller_qualname.rpartition(".")[0]
                local = f"{caller_module.path}::{package}.{name}"

                if local in self.functions:
                    return local

            matches = self.plsql_functions.get(name, [])
            return matches[0] if len(matches) == 1 else None

        if caller_module is not None and caller_module.language == "tsql":
            return self._tsql_function(name, caller_module, caller_qualname)

        if caller_module is not None and caller_module.language == "abl":
            wanted = name.lower()
            local_exact = [
                k for k in self.abl_by_name.get(wanted, [])
                if k.startswith(f"{caller_module.path}::")
            ]
            if len(local_exact) == 1:
                return local_exact[0]
            matches = self.abl_by_name.get(wanted, [])
            return matches[0] if len(matches) == 1 else None

        call_arity = None
        if caller_module is not None and caller_module.language == "elixir":
            base, sep, raw_arity = name.rpartition("/")
            if sep and raw_arity.isdigit():
                name, call_arity = base, int(raw_arity)
            if caller_module.language == "elixir" and "." in name:
                head, suffix = name.split(".", 1)
                owner = caller_qualname.rpartition(".")[0]
                imported = caller_module.imports.get(
                    f"{owner}::{head}"
                ) or caller_module.imports.get(head)
                if imported:
                    name = f"{imported}.{suffix}"
        # Indexed by base name (see __init__) rather than scanning every
        # function on every call, which made resolution O(calls x functions).
        exact = [
            key
            for key, qualname, n_params in self.elixir_by_base.get(name, ())
            if (qualname == name and (call_arity is None or n_params == call_arity))
            or (call_arity is not None and qualname == f"{name}/{call_arity}")
            or (call_arity is None and qualname.startswith(f"{name}/"))
        ]
        if len(exact) == 1:
            return exact[0]
        if caller_module is not None:
            if "." not in name:
                key = f"{caller_module.path}::{name}"
                if key in self.functions:
                    return key
                if caller_module.language == "elixir" and caller_module.name:
                    owner = caller_qualname.rpartition(".")[0] or caller_module.name
                    suffix = f"/{call_arity}" if call_arity is not None else ""
                    key = f"{caller_module.path}::{owner}.{name}{suffix}"
                    if key in self.functions:
                        return key
                    key = f"{caller_module.path}::{owner}.{name}"
                    if key in self.functions:
                        target = self.functions[key]
                        if call_arity is None or len(target[1].params) == call_arity:
                            return key
            for prefix in ("self.", "this.", "cls."):
                if name.startswith(prefix) and "." in caller_qualname:
                    cls = caller_qualname.split(".")[0]
                    key = f"{caller_module.path}::{cls}.{name[len(prefix) :]}"
                    if key in self.functions:
                        return key
        if caller_module is not None and caller_module.language == "asp" and "." not in name:
            wanted = name.lower()
            seen_mods: set[str] = set()
            queue: list[Module] = [caller_module]
            matches: list[str] = []
            while queue:
                mod = queue.pop(0)
                if mod.path in seen_mods:
                    continue
                seen_mods.add(mod.path)
                for fn in mod.functions:
                    if fn.qualname.lower() == wanted:
                        key = f"{mod.path}::{fn.qualname}"
                        if mod.path == caller_module.path:
                            return key
                        matches.append(key)
                for target_mod in mod.imports.values():
                    inc = self.module(target_mod)
                    if inc is not None and inc.path not in seen_mods:
                        queue.append(inc)
            if len(matches) == 1:
                return matches[0]
            return None
        if caller_module is not None and caller_module.language == "java":
            # A file is named after one class. A call into another class of it is
            # written `<package>.Cleaner.Cleaner.clean`, which names no module, and
            # `Cleaner.sweep()` without an import means a class of the same package.
            package = caller_module.name.rpartition(".")[0]
            owner, _, method = name.rpartition(".")
            cls = owner.rpartition(".")[2]
            if owner in {cls, f"{package}.{cls}.{cls}".lstrip(".")}:
                # A package is a folder, so the class next to the caller is meant. Modules
                # of one repository can share a package: only then look at other folders.
                folder = caller_module.path.rpartition("/")[0]
                named = self.by_name.get(f"{package}.{cls}".lstrip("."))
                for path in (
                    caller_module.path,
                    self.java_classes.get((folder, package, cls)),
                    named and named.path,
                    self.java_classes.get(("*", package, cls)),
                ):
                    if (key := f"{path}::{cls}.{method}") in self.functions:
                        return key
        found = self.split(name)
        if found is None:
            if caller_module is not None and caller_module.language == "scala":
                # `OrderRepository.insert`: resolved by the type the analyzer
                # read off the receiver, when exactly one Scala type declares it.
                matches = self.scala_by_type.get(name, [])
                return matches[0] if len(matches) == 1 else None
            if caller_module is not None and caller_module.language == "vbnet":
                if name.startswith("this.") and "." in caller_qualname:
                    cls = caller_qualname.rpartition(".")[0]
                    method_name = name[5:]
                    local_key = f"{caller_module.path}::{cls}.{method_name}"
                    if local_key in self.functions:
                        return local_key
                    short_cls = cls.rsplit(".", 1)[-1]
                    matches = [
                        key
                        for key in self.vbnet_by_type.get(f"{short_cls}.{method_name}".lower(), [])
                        if key.startswith(f"{caller_module.path}::")
                    ]
                    if len(matches) == 1:
                        return matches[0]
                matches = self.vbnet_by_type.get(name.lower(), [])
                return matches[0] if len(matches) == 1 else None
            if caller_module is not None and caller_module.language == "go":
                caller_directory = caller_module.path.rpartition("/")[0]
                matches = [
                    key
                    for key in self.go_by_type.get(name, [])
                    if key.partition("::")[0].rpartition("/")[0] == caller_directory
                ]
                return matches[0] if len(matches) == 1 else None
            # A local class used qualified by its own module path is the only other case.
            return None
        mod, attr = found
        return self._in_module(mod, attr)

    def _fortran_module_function(self, module_name: str, procedure: str) -> str | None:
        path = self.fortran_modules.get(module_name.lower())
        if path is None:
            return None
        target_module = self.modules_by_path.get(path)
        if target_module is None or not target_module.exports:
            return None
        local = next(
            (
                qualname
                for name, qualname in target_module.exports.items()
                if name.lower() == procedure.lower()
            ),
            None,
        )
        if local is None:
            return None
        key = f"{path}::{local}".lower()
        return self.fortran_functions.get(key)

    def _fortran_function(
        self, name: str, caller_module: Module, caller_qualname: str
    ) -> str | None:
        """Resolve a Fortran call through local procedures and `use` imports."""
        if "%" in name or "(" in name:
            return None
        local_prefix = f"{caller_module.path}::"

        def lookup(candidate: str) -> str | None:
            return self.fortran_functions.get(candidate.lower())

        for candidate in (
            f"{local_prefix}{caller_qualname}.{name}",
            f"{local_prefix}{name}",
        ):
            found = lookup(candidate)
            if found is not None:
                return found
        owner, separator, _rest = caller_qualname.rpartition(".")
        if separator:
            found = lookup(f"{local_prefix}{owner}.{name}")
            if found is not None:
                return found

        imported = next(
            (
                target
                for local, target in caller_module.imports.items()
                if local.lower() == name.lower()
            ),
            None,
        )
        if imported is not None:
            if "." in imported:
                module_name, _, procedure = imported.partition(".")
                return self._fortran_module_function(module_name, procedure)
            return self._fortran_module_function(imported, name)

        matches: list[str] = []
        for target in set(caller_module.imports.values()):
            if "." in target:
                continue
            found = self._fortran_module_function(target, name)
            if found is not None and found not in matches:
                matches.append(found)
        return matches[0] if len(matches) == 1 else None

    def async_target(self, name: str, caller_module: Module | None = None) -> str | None:
        """`sync_inventory.delay` -> the `sync_inventory` function (enqueued, not called)."""
        for suffix in _ASYNC_SUFFIXES:
            if name.endswith(suffix):
                return self.function(name[: -len(suffix)], caller_module)
        return None

    def cls(self, name: str) -> tuple[Module, Class] | None:
        if "::" in name:
            return self.classes.get(name)
        found = self.split(name)
        if found is None:
            return None
        mod, attr = found
        return self.classes.get(
            f"{mod.path}::{mod.exports.get(attr, attr) if mod.exports else attr}"
        )
