#!/bin/bash
# The installed system's first boot, as root (desk's package: postinstall): makes it desk's guest
# instead of Setup Assistant, then powers it off, which the build waits for (desk/macos.py). The log
# goes to the host as it grows and ends with "desk: done", or "desk: failed: WHY".
LOG=/private/var/log/desk-firstboot.log
exec >>"$LOG" 2>&1
report() {
    for _ in $(seq 60); do
        gw=$(route -n get default 2>/dev/null | awk '/gateway/{print $2}')
        url="http://$gw:@DESK_PORT@/@DESK_TOKEN@/firstboot"
        if [ -n "$gw" ] && curl -fsS --max-time 10 --data-binary @"$LOG" "$url" >/dev/null; then
            return
        fi
        sleep 2
    done
}
# A step that fails ends it with its line, and the VM goes off, which the build waits for.
trap 'set +x; echo "desk: failed: line $LINENO: $BASH_COMMAND"; report; shutdown -h now' ERR
set -e -o pipefail
echo "desk: first boot of macOS $(sw_vers -productVersion) ($(sw_vers -buildVersion))"
# Started while the installer finishes (postinstall): until it has, and the login window is up.
for _ in $(seq 120); do
    if pgrep -x loginwindow >/dev/null && [ ! -e "${1:-/nonexistent}" ]; then
        break
    fi
    sleep 5
done
report
set -x

# The account, an administrator whose password is its name, with desk's key, as root has too
# (PermitRootLogin prohibit-password), and sudo without a password.
if ! dscl . -read /Users/desk >/dev/null 2>&1; then
    # It reports an error (-14120) and makes the account all the same: dscl says whether it did.
    sysadminctl -addUser desk -fullName desk -password '@PASSWORD@' -admin -shell /bin/zsh || true
fi
dscl . -read /Users/desk UniqueID >/dev/null
# An administrator, as macOS's membership cache has it too: made this early, the account is in the
# admin group's records and not in the cache, which SSH's access check (pam_sacl) and the password
# dialogs ask.
dseditgroup -o edit -a desk -t user admin
dsmemberutil flushcache
dsmemberutil checkmembership -U desk -G admin | grep -q "is a member"
createhomedir -c -u desk
for dir in /Users/desk/.ssh /var/root/.ssh; do
    mkdir -p "$dir"
    echo '@SSH_PUBKEY@' > "$dir/authorized_keys"
    chmod 700 "$dir"
    chmod 600 "$dir/authorized_keys"
done
chown -R desk:staff /Users/desk/.ssh
echo 'desk ALL=(ALL) NOPASSWD: ALL' > /etc/sudoers.d/desk
chmod 440 /etc/sudoers.d/desk

# Logged in at every boot: sysadminctl -autologin fails over SSH (error 22), loginwindow reads these.
echo '@KCPASSWORD@' | base64 -D > /etc/kcpassword
chmod 600 /etc/kcpassword
defaults write /Library/Preferences/com.apple.loginwindow autoLoginUser desk

# Setup Assistant, the system's part (skipped by .AppleSetupDone, which postinstall writes) and the
# account's, Keyboard Setup Assistant (QEMU's USB keyboard, vendor 1575, as ANSI), no windows
# reopened at login.
prefs=/Users/desk/Library/Preferences
mkdir -p "$prefs"
for key in DidSeeAccessibility DidSeeActivationLock DidSeeAppearanceSetup DidSeeApplePaySetup DidSeeAppStore \
        DidSeeAutoUpdatePrompt DidSeeAvatarSetup DidSeeCloudSetup DidSeeiCloudLoginForStorageServices \
        DidSeeIntelligence DidSeeLockdownMode DidSeePrivacy DidSeeScreenTime DidSeeSiriSetup DidSeeSyncSetup \
        DidSeeSyncSetup2 DidSeeTermsOfAddress DidSeeTouchIDSetup DidSeeTrueTone DidSeeWallpaper \
        SkipFirstLoginOptimization; do
    defaults write "$prefs/com.apple.SetupAssistant" "$key" -bool true
done
defaults write "$prefs/com.apple.SetupAssistant" LastSeenCloudProductVersion -string "$(sw_vers -productVersion)"
defaults write "$prefs/com.apple.SetupAssistant" LastSeenBuddyBuildVersion -string "$(sw_vers -buildVersion)"
defaults write "$prefs/com.apple.loginwindow" TALLogoutSavesState -bool false
defaults write "$prefs/.GlobalPreferences" NSQuitAlwaysKeepsWindows -bool false
# The wheel scrolls as in other guests (desk scroll: positive is down), not the "natural" way.
defaults write "$prefs/.GlobalPreferences" com.apple.swipescrolldirection -bool false
# No widgets on the desktop: the weather and the calendar would change every screenshot.
defaults write "$prefs/com.apple.WindowManager" StandardHideWidgets -int 1
# No screen saver: after 20 idle minutes it plays an aerial video, decoded on the CPU without a GPU,
# which keeps two vCPUs busy and hides the desktop from screenshots. The account's setting is its
# Mac's (ByHost), the one OpenCore presents in every run.
uuid=$(ioreg -rd1 -c IOPlatformExpertDevice | awk -F'"' '/IOPlatformUUID/ {print $4}')
mkdir -p "$prefs/ByHost"
defaults write "$prefs/ByHost/com.apple.screensaver.$uuid" idleTime -int 0
defaults write /Library/Preferences/com.apple.screensaver idleTime -int 0
chown -R desk:staff "$prefs"
defaults write /Library/Preferences/com.apple.keyboardtype keyboardtype -dict-add 1-1575-0 -int 40

# No sleep and no updates fetched or installed: a guest that sleeps or changes by itself is no guest
# for tests. macOS 26 drops AutomaticCheckEnabled: it still looks for updates and shows a badge.
pmset -a sleep 0 displaysleep 0 disksleep 0 powernap 0
for key in AutomaticDownload AutomaticallyInstallMacOSUpdates ConfigDataInstall CriticalUpdateInstall; do
    defaults write /Library/Preferences/com.apple.SoftwareUpdate "$key" -bool false
done
defaults write /Library/Preferences/com.apple.commerce AutoUpdate -bool false
for key in HostName LocalHostName ComputerName; do
    scutil --set "$key" desk-macos
done

# Remote Login must be on before desk can grant it Full Disk Access in Sharing after login.
launchctl enable system/com.openssh.sshd
rm -f /Library/LaunchDaemons/desk.firstboot.plist /usr/local/libexec/desk-firstboot.sh
set +x
echo "desk: done"
report
shutdown -h now
