"""Runs over SSH in CLT's Python. Reduce log show's NDJSON in the guest: even an idle
minute can give 8 MiB of it. One output line per event, including multi-line messages."""

import base64
import json
import os
import pwd
import stat
import subprocess
import sys
import time

# The image has no radios or iCloud account. Match system paths, not the name of
# a program the run might have built. For shared services, only known messages.
NOISE = {
    "/usr/sbin/BlueTool",
    "/usr/sbin/bluetoothd",
    "/usr/sbin/WirelessRadioManagerd",
    "/System/Library/CoreServices/audioaccessoryd",
    "/System/Library/CoreServices/WiFiAgent.app/Contents/MacOS/WiFiAgent",
    "/usr/libexec/searchpartyuseragent",
    "/usr/libexec/findmylocateagent",
    "/System/Library/PrivateFrameworks/CloudKitDaemon.framework/Support/cloudd",
    "/System/Library/PrivateFrameworks/PrivateCloudCompute.framework/privatecloudcomputed.app/Contents/MacOS/privatecloudcomputed",
}
PREFIXES = {
    "/usr/libexec/runningboardd": ("memorystatus_control error: MEMORYSTATUS_CMD_CONVERT_MEMLIMIT_MB(",),
    "/usr/libexec/dasd": ("volume does not support data protection, stripping SQLITE_OPEN_FILEPROTECTION_",),
    "/usr/libexec/timed": ("Command 'TMSetAuthenticatedSourceTime' included mach time when not expected",),
    "/usr/sbin/cfprefsd": ("rejecting write of key(s) <private> in { com.apple.apsd,",),
    "/System/Library/PrivateFrameworks/ApplePushService.framework/apsd": (
        "Couldn't write values for keys (\n    APSTokenValidation",
        "Couldn't write values for keys (\n    APSLastFullHandshake",
    ),
}
XPROTECT = "/Library/Apple/System/Library/CoreServices/XProtect.app/Contents/MacOS/XProtectRemediator"


def journal(records):
    count = 0
    for record in records:
        event = json.loads(record)
        if "finished" in event:
            if event["finished"] == 1 and event["count"] == count:
                return
            break
        count += 1
        path = event["processImagePath"]
        message = event["eventMessage"]
        if path in NOISE or message.startswith(PREFIXES.get(path, ())):
            continue
        if path.startswith(XPROTECT) and (
            message == "Unhandled type"
            or message.startswith("Error querying cloud docs root URL: Error Domain=NSPOSIXErrorDomain Code=2 ")
        ):
            continue
        process = os.path.basename(path)
        yield (
            f"{event['timestamp']} {event['messageType']} {process}[{event['processID']}]: "
            + " ".join(message.splitlines())
        )
    raise ValueError("log show did not return a complete log")


def show(since):
    cmd = [
        "/usr/bin/log",
        "show",
        "--start",
        f"@{int(since)}",
        "--style",
        "ndjson",
        "--no-backtrace",
        "--predicate",
        "messageType == error OR messageType == fault",
    ]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE) as log:
        for line in journal(log.stdout):
            print(line)
    if log.returncode:
        sys.exit(f"log show failed (exit {log.returncode})")
    print("=== end")


def reports(since, user):
    # root's home is /var/root, not the home of the logged-in user.
    remaining = 64 * 1024 * 1024
    for home in ("/", pwd.getpwnam(user).pw_dir):
        directory = os.path.join(home, "Library/Logs/DiagnosticReports")
        try:
            names = os.listdir(directory)
        except OSError as e:
            print(json.dumps({"error": str(e)}))
            continue
        for name in sorted(names):
            if not name.endswith(".ips"):
                continue
            try:
                path = os.path.join(directory, name)
                info = os.lstat(path)
                if info.st_mtime < since or not stat.S_ISREG(info.st_mode):
                    continue
                with open(path, "rb") as src:
                    content = src.read(remaining + 1)
                if len(content) > remaining:
                    raise ValueError(f"{name} exceeds the 64 MiB total for diagnostic reports")
                remaining -= len(content)
                print(json.dumps({"name": name, "data": base64.b64encode(content).decode()}))
            except (OSError, ValueError) as e:
                print(json.dumps({"error": str(e)}))
    print("=== end")


if __name__ == "__main__":
    if sys.argv[1] == "journal":
        show(float(sys.argv[2]))
    else:
        # ReportCrash may still be writing when the command that crashed returns.
        time.sleep(float(sys.argv[4]))
        reports(float(sys.argv[2]), sys.argv[3])
