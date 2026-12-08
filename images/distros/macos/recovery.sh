#!/bin/sh
# In macOS Recovery's Terminal, fetched from the host that typed the line in (desk/macos.py): erases
# the blank system disk and starts the install with desk's package. The installer restarts the VM
# once it has prepared the install. The log goes to the host as it grows; "desk: failed: WHY" ends it
# when the install cannot start.
U="http://$(route -n get default | awk '/gateway/{print $2}'):@DESK_PORT@/@DESK_TOKEN@"
LOG=/tmp/desk-recovery.log
report() { curl -fsS --max-time 10 --data-binary @"$LOG" "$U/recovery" >/dev/null 2>&1; }
say() { echo "$*" | tee -a "$LOG"; report; }
fail() { say "desk: failed: $*"; exit 1; }

# The system disk: the one disk of the size the image gives it (OpenCore's and Recovery's are small).
want=@DISK_BYTES@
target=""
for d in $(diskutil list physical | awk '/^\/dev\/disk/ {print $1}'); do
    size=$(diskutil info "$d" | sed -n 's/.*Disk Size:.*(\([0-9]*\) Bytes).*/\1/p')
    [ "$size" = "$want" ] && target="$target $d"
done
set -- $target
[ $# -eq 1 ] || fail "not one disk of $want bytes but [$target]: $(diskutil list physical | tr '\n' ' ')"
say "erasing $1"
diskutil eraseDisk APFS "Macintosh HD" GPT "$1" >>"$LOG" 2>&1 || fail "diskutil eraseDisk $1"
curl -fsS -o /tmp/desk.pkg "$U/desk.pkg" || fail "fetching desk.pkg from the host"
app=$(ls -d /Install\ macOS*.app 2>/dev/null | head -n 1)
[ -n "$app" ] || fail "Recovery has no Install macOS app"
say "startosinstall of $app"
"$app/Contents/Resources/startosinstall" --agreetolicense --nointeraction --volume "/Volumes/Macintosh HD" \
    --installpackage /tmp/desk.pkg >>"$LOG" 2>&1 &
pid=$!
while kill -0 "$pid" 2>/dev/null; do
    sleep 15
    report
done
wait "$pid" || fail "startosinstall failed ($?)"
# It restarts the VM itself, which the build waits for.
say "startosinstall is done"
