"""Files that ship with fs but aren't Python: the Mac notifier (Swift) and the VS Code extension.

From a checkout they're at the repo root (`notifier/`, `vscode/`); in an installed package they're bundled under
`assistant/_bundled/` (see `pyproject.toml`). This finds them either way, and builds the extension package.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import zipfile
from pathlib import Path

_PKG = Path(__file__).resolve().parent


def path(name: str) -> Path | None:
    for p in (_PKG.parent / name, _PKG / "_bundled" / name):
        if p.exists():
            return p
    return None


def build_vsix(out_dir: Path) -> Path:
    """Package vscode/ as a .vsix (a zip with a manifest); no Node or vsce needed."""
    src = path("vscode")
    if not src:
        raise FileNotFoundError("the VS Code extension sources aren't in this install")
    pkg = json.loads((src / "package.json").read_text())
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"{pkg['publisher']}.{pkg['name']}-{pkg['version']}.vsix"
    manifest = f"""<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011">
  <Metadata><Identity Language="en-US" Id="{pkg['name']}" Version="{pkg['version']}" Publisher="{pkg['publisher']}"/>
    <DisplayName>{pkg['displayName']}</DisplayName><Description xml:space="preserve">{pkg['description']}</Description>
    <Tags>{','.join(pkg.get('keywords', []))}</Tags><Categories>Other</Categories>
    <Properties><Property Id="Microsoft.VisualStudio.Code.Engine" Value="{pkg['engines']['vscode']}"/></Properties></Metadata>
  <Installation><InstallationTarget Id="Microsoft.VisualStudio.Code"/></Installation><Dependencies/>
  <Assets><Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true"/>
    <Asset Type="Microsoft.VisualStudio.Services.Content.Details" Path="extension/README.md" Addressable="true"/></Assets>
</PackageManifest>"""
    types = """<?xml version="1.0" encoding="utf-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension=".json" ContentType="application/json"/><Default Extension=".js" ContentType="application/javascript"/>
<Default Extension=".md" ContentType="text/markdown"/><Default Extension=".svg" ContentType="image/svg+xml"/>
<Default Extension=".vsixmanifest" ContentType="text/xml"/></Types>"""
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", types)
        z.writestr("extension.vsixmanifest", manifest)
        for f in sorted(src.rglob("*")):
            if f.is_file() and not f.name.startswith("."):
                z.write(f, "extension/" + f.relative_to(src).as_posix())
    return out


def code_cli() -> str | None:
    """VS Code's command-line tool on macOS, Linux or Windows."""
    found = shutil.which("code") or shutil.which("code-insiders")
    if found:
        return found
    candidates = []
    if sys.platform == "darwin":
        candidates.append(Path("/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"))
    elif os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        candidates += [local / "Programs" / "Microsoft VS Code" / "bin" / "code.cmd",
                       Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Microsoft VS Code" / "bin" / "code.cmd"]
    else:
        candidates += [Path("/usr/bin/code"), Path("/snap/bin/code"), Path.home() / ".local/bin/code"]
    return next((str(p) for p in candidates if p.exists()), None)
