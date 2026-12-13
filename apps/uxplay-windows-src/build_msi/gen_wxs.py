#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Generate a WiX v4 .wxs from the release/ directory tree (explicit File list)."""
import os
import sys
import uuid
import html
from pathlib import Path

HERE = Path(__file__).resolve().parent
VERSION = sys.argv[1] if len(sys.argv) > 1 else "2.0.0.1738"
REL_ARG = sys.argv[2] if len(sys.argv) > 2 else "release"
RELEASE = HERE / REL_ARG
OUT = HERE / "product.wxs"
UPGRADE_CODE = "00000eaf-dcca-458f-ab77-aaef11ce4ba8"
NAMESPACE_UUID = uuid.UUID(UPGRADE_CODE)


def guid_for(rel):
    return str(uuid.uuid5(NAMESPACE_UUID, rel)).upper()


def safe_id(rel):
    s = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in rel)
    return ("f" + s) if (s and s[0].isdigit()) else s


# walk directory tree, skipping pdb files and the main exe (handled separately)
tree = {}
for root, dirs, files in os.walk(RELEASE):
    rel = os.path.relpath(root, RELEASE).replace("\\", "/")
    if rel == ".":
        rel = ""
    flist = sorted(f for f in files if not f.lower().endswith(".pdb")
                   and not (rel == "" and f == "uxplay-windows.exe")
                   and not (rel == "" and f == "mDNSResponder.exe"))
    if flist:
        tree[rel] = flist

component_ids = []


def dir_node(rel_dir, indent):
    pad = "  " * indent
    name = os.path.basename(rel_dir) if rel_dir else "uxplay-windows"
    dir_id = "INSTALLDIR" if rel_dir == "" else "dir_" + safe_id(rel_dir)
    # Root directory MUST carry its own Name, otherwise files spill into the
    # bare Program Files root.
    name_attr = f' Name="{html.escape(name)}"'
    lines = [f'{pad}<Directory Id="{dir_id}"{name_attr}>']
    # subdirectories
    for sub in sorted(tree.keys()):
        if sub != rel_dir and os.path.dirname(sub).replace("\\", "/") == rel_dir:
            lines += dir_node(sub, indent + 1)
    # component for files here
    files = tree.get(rel_dir, [])
    if files:
        cid = "comp_" + safe_id(rel_dir or "root")
        component_ids.append(cid)
        lines.append(f'{pad}  <Component Id="{cid}" Guid="{guid_for("comp:" + (rel_dir or "/"))}">')
        for i, f in enumerate(files):
            src = (rel_dir + "/" + f) if rel_dir else f
            kp = ' KeyPath="yes"' if i == 0 else ""
            lines.append(f'{pad}    <File Source="{REL_ARG}/{html.escape(src)}"{kp} />')
        lines.append(f'{pad}  </Component>')
    lines.append(f'{pad}</Directory>')
    return lines

dir_lines = dir_node("", 4)
comp_refs = "\n".join(f'      <ComponentRef Id="{c}" />' for c in component_ids)

wxs = f'''<?xml version="1.0" encoding="utf-8"?>
<Wix xmlns="http://wixtoolset.org/schemas/v4/wxs">
  <Package
    Name="uxplay-windows (Fullscreen Edition)"
    Manufacturer="community"
    Version="{VERSION}"
    UpgradeCode="{UPGRADE_CODE}"
    Language="1033"
    Scope="perMachine">

    <MajorUpgrade AllowDowngrades="yes" />
    <MediaTemplate EmbedCab="yes" />

    <StandardDirectory Id="ProgramFiles6432Folder">
{chr(10).join(dir_lines)}
    </StandardDirectory>

    <StandardDirectory Id="DesktopFolder" />

    <Component Id="AppExeComponent" Guid="{guid_for("appexe")}" Directory="INSTALLDIR">
      <File Id="AppExeFile" Source="{REL_ARG}/uxplay-windows.exe" KeyPath="yes">
        <Shortcut Id="StartMenuShortcut" Name="uxplay-windows (Fullscreen)"
                  Directory="ProgramMenuFolder" WorkingDirectory="INSTALLDIR" Advertise="no" />
      </File>
    </Component>

    <!-- Bonjour service: required for AirPlay mDNS discovery. Installing it
         through the MSI guarantees the service binary exists at a valid path
         and the service is running, which the app alone cannot do without an
         extra UAC prompt. -->
    <Component Id="BonjourComponent" Guid="{guid_for("bonjoursvc")}" Directory="INSTALLDIR">
      <File Id="MdnsResponderExe" Source="{REL_ARG}/mDNSResponder.exe" KeyPath="yes" />
      <ServiceInstall Id="BonjourServiceInstall"
                      Name="Bonjour Service"
                      DisplayName="Bonjour Service"
                      Description="Bonjour Service (mDNSResponder) used for AirPlay discovery"
                      Type="ownProcess"
                      Start="auto"
                      ErrorControl="normal">
        <ServiceDependency Id="Tcpip" />
      </ServiceInstall>
      <ServiceControl Id="BonjourServiceControl"
                      Name="Bonjour Service"
                      Start="install"
                      Stop="both"
                      Remove="uninstall"
                      Wait="no" />
    </Component>

    <Component Id="DesktopShortcutComponent" Guid="{guid_for("desktopsc")}" Directory="DesktopFolder">
      <RegistryValue Root="HKCU" Key="Software\\community\\uxplay-windows-fs"
                     Name="DesktopShortcut" Type="integer" Value="1" KeyPath="yes" />
      <Shortcut Id="DesktopShortcut" Name="AirPlay 全屏接收器"
                Target="[INSTALLDIR]uxplay-windows.exe" WorkingDirectory="INSTALLDIR" Advertise="no" />
    </Component>

    <Feature Id="MainFeature" Title="uxplay-windows" Level="1">
{comp_refs}
      <ComponentRef Id="AppExeComponent" />
      <ComponentRef Id="BonjourComponent" />
      <ComponentRef Id="DesktopShortcutComponent" />
    </Feature>

  </Package>
</Wix>
'''

OUT.write_text(wxs, encoding="utf-8")
print(f"wrote {OUT}: {len(component_ids)} components, {sum(len(v) for v in tree.values())} files")
