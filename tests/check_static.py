import ast
import os
import re
import sys
import tomllib

from support import REPO, Checks, fx_folder


TOP_LEVEL = ("hooks", "pmm", "pmm_writer", "project_readers", "x_writer")
FORBIDDEN_IMPORTS = ("ninesync_fx", "xfile", "fx", "mme")
# Layer of each module group, then the layers it may import from.
ALLOWED = {
    "common": {"common"},
    "top": {"common", "top"},
    "sync": {"common", "top", "sync"},
    "ui": {"common", "top", "sync", "ui"},
    "i18n": {"i18n"},
    "root": {"common", "top", "sync", "ui", "i18n"},
}


def sources():
    skipped = ("__pycache__", ".git", ".github", "debug-src", "docs", "tests", "src", "tools")
    for folder, dirs, files in os.walk(REPO):
        dirs[:] = [d for d in dirs if d not in skipped]
        for name in files:
            if name.endswith(".py"):
                yield os.path.join(folder, name)


def layer_of(parts):
    if parts[0] in ("common", "sync", "ui", "i18n"):
        return parts[0]
    if parts[0] in TOP_LEVEL:
        return "top"
    return "root"


# Resolves a relative import to a path of parts from the repo root.
def resolve(parts, node):
    base = list(parts[:-1])
    for _ in range(node.level - 1):
        base.pop()
    return base + (node.module.split(".") if node.module else [])


def check_imports(checks):
    bad_layer = []
    bad_module = []
    for path in sources():
        rel = os.path.relpath(path, REPO).replace(os.sep, "/")
        parts = rel[:-3].split("/")
        layer = layer_of(parts)
        for node in ast.walk(ast.parse(open(path, encoding="utf-8").read())):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names = [node.module]
            elif isinstance(node, ast.ImportFrom):
                target = resolve(parts, node)
                modules = [target] if target else [[a.name] for a in node.names]
                for module in modules:
                    if layer_of(module) not in ALLOWED[layer]:
                        bad_layer.append("%s -> %s" % (rel, ".".join(module)))
                continue
            else:
                continue
            bad_module += ["%s -> %s" % (rel, n) for n in names if n.split(".")[0] in FORBIDDEN_IMPORTS]
    checks.check("import layers run one way", not bad_layer, bad_layer or "")
    checks.check("no FX or effect imports", not bad_module, bad_module or "")


def check_versions(checks):
    with open(os.path.join(REPO, "blender_manifest.toml"), "rb") as handle:
        manifest = tomllib.load(handle)
    source = open(os.path.join(REPO, "__init__.py"), encoding="utf-8").read()
    found = re.search(r"ADDON_VERSION = \((\d+), (\d+), (\d+)\)", source)
    version = ".".join(found.groups())
    changelog = open(os.path.join(REPO, "CHANGELOG.md"), encoding="utf-8").read()
    checks.check("manifest id is ninesync", manifest["id"] == "ninesync")
    checks.check("manifest matches bl_info", manifest["version"] == version, version)
    checks.check("changelog lists the version", "## %s" % version in changelog)


# Create PMM copies the template's bytes into every exported file, so a drive or user
# folder left in it would ship to whoever the user sends their PMM to.
def check_template(checks):
    data = open(os.path.join(REPO, "assets", "kagamine.pmm"), "rb").read()
    found = [m.group().decode("cp932", "replace") for m in re.finditer(rb"[A-Za-z]?:\\[^\0]*|\\Users\\[^\0]*", data)]
    checks.check("PMM template holds no absolute paths", not found, found or "")


# FX is optional locally; --require-fx (used by CI) turns its absence into a failure.
def check_hooks(checks):
    folder = fx_folder()
    if folder is None:
        checks.check("FX checkout available", "--require-fx" not in sys.argv, "skipped hooks.py comparison")
        return
    own = open(os.path.join(REPO, "hooks.py"), "rb").read()
    other = open(os.path.join(folder, "hooks.py"), "rb").read()
    checks.check("hooks.py byte-identical in both repos", own == other)
    checks.check("FX has no pmm.py", not os.path.exists(os.path.join(folder, "pmm.py")))
    with open(os.path.join(folder, "blender_manifest.toml"), "rb") as handle:
        checks.check("FX module id", tomllib.load(handle)["id"] == "ninesync_fx")


if __name__ == "__main__":
    checks = Checks()
    check_imports(checks)
    check_versions(checks)
    check_template(checks)
    check_hooks(checks)
    checks.finish()
