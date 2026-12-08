#!/bin/bash
# Run as root over SSH once the installed system is up (desk/macos.py): the Command Line Tools, from
# Apple's software update without an Apple ID, and desk's helper (axdump.swift, copied into
# /tmp/desk-install first), built with them.
set -euo pipefail
# Makes softwareupdate offer the Command Line Tools, as the "install the tools" dialog does.
touch /tmp/.com.apple.dt.CommandLineTools.installondemand.in-progress
label=""
for attempt in 1 2 3; do
    label=$(softwareupdate --list 2>&1 | sed -n 's/^[* ]*Label: \(Command Line Tools for Xcode.*\)$/\1/p' |
        sort -V | tail -n 1) || true
    [ -n "$label" ] && break
    sleep 30
done
if [ -z "$label" ]; then
    echo "softwareupdate offers no Command Line Tools" >&2
    exit 1
fi
softwareupdate --install "$label" --agree-to-license
rm -f /tmp/.com.apple.dt.CommandLineTools.installondemand.in-progress
xcode-select --print-path
mkdir -p /usr/local/bin
swiftc -O -o /usr/local/bin/axdump /tmp/desk-install/axdump.swift
rm -rf /tmp/desk-install
