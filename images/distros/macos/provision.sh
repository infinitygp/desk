#!/bin/bash
# Every cold run: the guest's own name (passt hands it the host's otherwise) and the time zone desk
# gives guests. The zone by its link, as systemsetup -settimezone fails over SSH (error -99) and
# sets it only later; the notification is what running programs (the menu bar's clock) listen for.
set -euo pipefail
for key in HostName LocalHostName ComputerName; do
    scutil --set "$key" desk-macos
done
zone=/var/db/timezone/zoneinfo/$DESK_TIMEZONE
if [ ! -f "$zone" ]; then
    echo "macOS has no time zone $DESK_TIMEZONE ($zone)" >&2
    exit 1
fi
ln -sf "$zone" /etc/localtime
notifyutil -p com.apple.system.timezone
