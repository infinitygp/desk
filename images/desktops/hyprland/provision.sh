#!/bin/bash
# Hyprland's part of provisioning: runs as root in the booted golden image right before the warm
# state is saved, after what every desktop image gets (images/shared/desktop.sh). Hyprland reads
# its configuration again when the file changes.
set -euo pipefail
install -d -o tester -g tester /home/tester/.config /home/tester/.config/hypr
# The keyboard layout desk types through; a still screen (no animations, no wallpaper of its own
# that moves); no update news. Hyprland itself never locks or blanks the screen.
# The first session has already started. If it generated Lua despite the .conf, removing
# the Lua file would only have Hyprland generate it again with the US layout at next login.
if [ -f /home/tester/.config/hypr/hyprland.lua ]; then
    install -o tester -g tester -m 0644 /dev/stdin /home/tester/.config/hypr/hyprland.lua <<LUA
hl.monitor({ output = "", mode = "preferred", position = "auto", scale = 1 })
hl.config({
    input = { kb_layout = "$DESK_LAYOUT" },
    animations = { enabled = false },
    misc = {
        disable_hyprland_logo = true,
        disable_splash_rendering = true,
        force_default_wallpaper = 0,
    },
    ecosystem = { no_update_news = true, no_donation_nag = true },
})
hl.bind("SUPER + Return", hl.dsp.exec_cmd("kitty"))
LUA
    exit 0
fi

cat > /home/tester/.config/hypr/hyprland.conf <<CONF
monitor = , preferred, auto, 1

input {
    kb_layout = $DESK_LAYOUT
}

animations {
    enabled = false
}

misc {
    disable_hyprland_logo = true
    disable_splash_rendering = true
    force_default_wallpaper = 0
}

ecosystem {
    no_update_news = true
    no_donation_nag = true
}

bind = SUPER, Return, exec, kitty
CONF
chown tester:tester /home/tester/.config/hypr/hyprland.conf
