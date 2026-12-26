#!/bin/sh
# Chaos Box: one-time installation on the Protectli VP2420e (Ubuntu Server 22.04).
#
# Run it once, from the folder of the program, on the day the computer arrives:
#     sudo sh install.sh check     looks at the computer and changes nothing
#     sudo sh install.sh           installs
# Both save a report as chaosbox-report.txt beside this script. The script can be run again at any time.
# It installs what the program needs, sets up the web page as a service that starts with
# the computer, and ends by printing the address of the web page. After that everything is
# done from the web page.
#
# It changes nothing in the network settings of the control link (WiFi). The four wired
# ports are used like this, and can be changed on the web page (Hälsa, Ports) afterwards:
#     port 1 and 2: the inline bridge (1 towards the PLC, 2 towards the devices), no address
#     port 3:       net load, and sender of the bench loop
#     port 4:       receiver of the bench loop
# Run on Ubuntu 22.04 and 24.04 test machines on every change (tests/install_check.py).
# NOT YET RUN ON THE REAL COMPUTER.
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
CONF=/etc/chaosbox.conf
UNIT=/etc/systemd/system/chaosbox.service
MODE=${1:-install}
STEP="start"

# ---------------------------------------------------------------- the report
# Everything about this computer that matters for the installation, as text. It changes nothing.
# Passwords and the access code of the web page are left out.
wired_ports() {   # the wired ports the box can use: no USB adapter, no port that is a part of another one
    # On a computer with more than four wired ports, name the four yourself, in the order PLC side,
    # device side, load, bench receiver:  sudo CHAOSBOX_PORTS="enp1s0 enp2s0 enp3s0 enp4s0" sh install.sh
    if [ -n "${CHAOSBOX_PORTS:-}" ]; then for n in $CHAOSBOX_PORTS; do echo "$n"; done; return; fi
    for n in $(ls /sys/class/net | grep -E '^(en|eth)' | sort); do
        grep -q '^usb:' "/sys/class/net/$n/device/modalias" 2>/dev/null && continue
        [ -e "/sys/class/net/$n/master" ] && continue
        echo "$n"
    done
}
usb_ports() {
    for n in $(ls /sys/class/net | grep -E '^(en|eth)' | sort); do
        grep -q '^usb:' "/sys/class/net/$n/device/modalias" 2>/dev/null && echo "$n"
    done
    true
}
has_addr() { ip -4 -o addr show dev "$1" 2>/dev/null | grep -q inet; }
have_all() {      # is everything the program needs already on this computer?
    command -v python3 >/dev/null && command -v tc >/dev/null && command -v ethtool >/dev/null \
        && python3 -c 'import sys; sys.version_info >= (3, 11) or __import__("tomli")' 2>/dev/null \
        && modinfo sch_netem >/dev/null 2>&1
}
report() {
    echo "Chaos Box installation report, $(date -u '+%Y-%m-%d %H:%M:%S') UTC"
    echo "Program version: $(sed -n 's/^VERSION *= *"\(.*\)"/\1/p' "$HERE/pnlast/__init__.py" 2>/dev/null)"
    echo "Asked for: $MODE. Step reached: $STEP. Result code: ${1:-0}"
    echo
    echo "--- System"
    sed -n 's/^PRETTY_NAME=//p' /etc/os-release 2>/dev/null
    echo "Kernel $(uname -r), $(uname -m)"
    df -h / 2>/dev/null | tail -1
    echo
    echo "--- Network ports (name, driver, cable, kind)"
    for n in $(ls /sys/class/net | sort); do
        [ "$n" = lo ] && continue
        drv=$(basename "$(readlink "/sys/class/net/$n/device/driver" 2>/dev/null)" 2>/dev/null || true)
        kind=wired
        case "$n" in wl*) kind=WiFi;; esac
        grep -q '^usb:' "/sys/class/net/$n/device/modalias" 2>/dev/null && kind="USB adapter (service port)"
        [ -e "/sys/class/net/$n/device" ] || kind=virtual
        echo "$n  driver=${drv:-none}  cable=$(cat "/sys/class/net/$n/carrier" 2>/dev/null || echo "?")  $kind"
    done
    echo
    echo "--- Addresses"
    ip -br addr 2>/dev/null || true
    echo
    echo "--- Network settings of the system"
    for f in /etc/netplan/*.yaml; do
        [ -f "$f" ] || continue
        echo "$f:"
        sed 's/password:.*/password: (removed)/; s/^/    /' "$f" 2>/dev/null || true
    done
    command -v networkctl >/dev/null && networkctl list --no-pager 2>/dev/null || true
    echo "NetworkManager: $(systemctl is-active NetworkManager 2>/dev/null || true)   systemd-networkd: $(systemctl is-active systemd-networkd 2>/dev/null || true)"
    command -v nmcli >/dev/null 2>&1 && nmcli -t -f DEVICE,TYPE,STATE device 2>/dev/null || true
    for f in /etc/NetworkManager/conf.d/*.conf; do [ -f "$f" ] && { echo "$f:"; sed 's/^/    /' "$f"; }; done
    echo "firewall: $(ufw status 2>/dev/null | head -1 || echo "no ufw")"
    echo "sleep: $(systemctl is-enabled sleep.target 2>/dev/null || true)   screen login: $(systemctl is-active display-manager 2>/dev/null || true)"
    echo
    echo "--- What the program needs"
    echo "python3: $(python3 --version 2>&1 || true)"
    for c in tc ethtool wpa_supplicant netplan ssh-keygen; do
        if command -v "$c" >/dev/null; then echo "$c: there"; else echo "$c: MISSING"; fi
    done
    if modinfo sch_netem >/dev/null 2>&1; then echo "disturbance module (sch_netem): there"; else echo "disturbance module (sch_netem): MISSING (installed by the installation)"; fi
    if ping -c 1 -W 3 archive.ubuntu.com >/dev/null 2>&1; then echo "internet: works"; else echo "internet: NO ANSWER"; fi
    echo
    echo "--- The Chaos Box service"
    if [ -f "$CONF" ]; then grep -v '^TOKEN=' "$CONF" || true; else echo "not installed yet (no $CONF)"; fi
    if [ -f "$UNIT" ]; then
        echo "service: $(systemctl is-active chaosbox 2>/dev/null || true)"
        journalctl -u chaosbox -n 40 --no-pager 2>/dev/null | sed 's/token=[^ ]*/token=(removed)/g; s/--token[ =][^ ]*/--token (removed)/g' || true
    fi
}
verdict() {       # the short answer to "can I install?"
    n=$(wired_ports | wc -l)
    w=$(ls /sys/class/net | grep -E '^wl' | head -1 || true)
    echo "=== In short"
    if [ "$n" -gt 4 ] && [ -z "${CHAOSBOX_PORTS:-}" ]; then
        echo "ATTENTION  $n wired ports found ($(wired_ports | tr '\n' ' ')), the box uses the first four. If one of the"
        echo "           others is the right one, name the four yourself (see the top of install.sh)"
    elif [ "$n" -ge 4 ]; then echo "OK         four wired ports found: $(wired_ports | head -4 | tr '\n' ' ')"
    else echo "ATTENTION  only $n wired ports found, the box needs four"; fi
    if [ -n "$w" ]; then echo "OK         WiFi card found: $w"
    else echo "ATTENTION  no WiFi card found: the page is then reached only through a USB network adapter"; fi
    if [ -n "$(usb_ports)" ]; then echo "OK         USB network adapter found: $(usb_ports | tr '\n' ' ')"
    else echo "NOTE       no USB network adapter plugged in (needed only without WiFi)"; fi
    if ping -c 1 -W 3 archive.ubuntu.com >/dev/null 2>&1; then echo "OK         internet works"
    elif have_all; then echo "OK         no internet, but everything the program needs is already installed"
    elif [ -n "$w" ] && { command -v wpa_supplicant >/dev/null 2>&1 || systemctl is-active --quiet NetworkManager 2>/dev/null; }; then
        echo "NOTE       no internet yet: the installation asks for your WiFi first and fetches what it needs over it"
    else echo "ATTENTION  no internet, and the WiFi cannot be set up before the installation has fetched its program:"
         echo "           this one time use a cable from a router, or a phone on a USB cable with USB tethering switched on"; fi
    if systemctl is-active --quiet NetworkManager 2>/dev/null; then
        echo "NOTE       this Ubuntu runs its network with NetworkManager (desktop version). The installation handles"
        echo "           that, but it is tested on test machines only without it: send the report file after the installation"
    fi
    case "$(sed -n 's/^VERSION_ID=//p' /etc/os-release 2>/dev/null | tr -d '"')" in
        22.04|24.04) echo "OK         $(sed -n 's/^PRETTY_NAME=//p' /etc/os-release | tr -d '"') (the installation is tested on it)";;
        *) echo "ATTENTION  $(sed -n 's/^PRETTY_NAME=//p' /etc/os-release | tr -d '"'): the installation is tested on Ubuntu 22.04 and 24.04 only";;
    esac
}
save_report() {   # beside this script (the USB stick), or in /tmp when that cannot be written
    code=$1
    out="$HERE/chaosbox-report.txt"
    { verdict; echo; report "$code"; } > "$out" 2>&1 || { out=/tmp/chaosbox-report.txt; { verdict; echo; report "$code"; } > "$out" 2>&1 || true; }
    echo
    echo "A report about this computer is saved as $out"
    echo "(no password and no access code in it). Send that file if something did not work."
}

if [ "$MODE" = check ]; then
    verdict
    save_report 0
    echo "Nothing was changed on the computer."
    exit 0
fi
[ "$MODE" = install ] || { echo "Use: sudo sh install.sh        (install)"; echo "     sudo sh install.sh check  (only look, change nothing)"; exit 1; }
[ "$(id -u)" = 0 ] || { echo "Run it with sudo: sudo sh install.sh"; exit 1; }
# (the name of this variable is used nowhere else in the script: the report must not change it)
trap 'exit_code_at_end=$?; stty echo 2>/dev/null || true; save_report "$exit_code_at_end"; [ "$exit_code_at_end" = 0 ] || echo "THE INSTALLATION STOPPED at step: $STEP. Nothing is broken: fix what the text above says and run it again."' EXIT

# WiFi comes FIRST (since 0.3.11): where the only internet is the WiFi (Mattias 26 Dec 2026), the packages below
# are fetched over it. No cable to a router is needed then.
# WiFi for the control link. Asked at the keyboard of the box, and asked again as long as the WiFi has no
# address (wrong name or password), also when the script is run a second time. Without WiFi the box is reached
# through the service port (a USB network adapter, see below). WIFI_NAME / WIFI_PASSWORD can also be given beforehand.
STEP="1 WiFi"
echo "1/4 WiFi ..."
WLAN=$(ls /sys/class/net | grep -E '^wl' | head -1 || true)
NETPLAN_WIFI=/etc/netplan/60-chaosbox-wifi.yaml
esc() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }
wifi_write() {
    cat > "$NETPLAN_WIFI" <<WIFIEOF
network:
  version: 2
  wifis:
    $WLAN:
      dhcp4: true
      access-points:
        "$(esc "$WIFI_NAME")":
          password: "$(esc "${WIFI_PASSWORD:-}")"
WIFIEOF
    chmod 600 "$NETPLAN_WIFI"
    if ! netplan generate 2>/dev/null; then
        rm -f "$NETPLAN_WIFI"
        echo "The WiFi settings were not accepted by the system, so WiFi is NOT set up."
        return 1
    fi
    netplan apply 2>/dev/null || true
    i=0   # give the WiFi up to 30 s to connect, so its address can be printed at the end
    while [ "$i" -lt 30 ] && ! has_addr "$WLAN"; do i=$((i + 1)); sleep 1; done
    if has_addr "$WLAN"; then echo "WiFi $WIFI_NAME is connected on $WLAN."; return 0; fi
    echo "WiFi $WIFI_NAME is set up on $WLAN but has NOT connected. Most often the name or the password is wrong"
    echo "(both must be typed exactly, with capital and small letters)."
    return 1
}
if [ -n "$WLAN" ] && ! has_addr "$WLAN" && ! command -v wpa_supplicant >/dev/null 2>&1 \
        && ! systemctl is-active --quiet NetworkManager 2>/dev/null; then
    echo "This computer has a WiFi card ($WLAN) but not yet the program that runs it (wpa_supplicant). It is fetched"
    echo "from the internet, so this one time the computer needs internet another way: a cable to a router, or a"
    echo "phone on a USB cable with USB tethering (internet sharing) switched on."
fi
if [ -z "$WLAN" ]; then
    echo "No WiFi card was found in this computer. The box is reached through the service port."
elif [ -n "${WIFI_NAME:-}" ]; then
    wifi_write || true
elif has_addr "$WLAN"; then
    echo "WiFi is already connected on $WLAN."
elif [ -t 0 ]; then
    tries=0
    while [ "$tries" -lt 3 ]; do
        tries=$((tries + 1))
        echo
        echo "WiFi: the laptop reaches the web page of the box over your WiFi."
        printf "Name of the WiFi network (just press Enter to go on without WiFi): "
        read -r WIFI_NAME
        [ -n "$WIFI_NAME" ] || break
        printf "Password of the WiFi network (not shown while you type): "
        stty -echo; read -r WIFI_PASSWORD; stty echo; echo
        if wifi_write; then break; fi
        echo "Try again (attempt $tries of 3)."
    done
fi
# A phone on a USB cable with USB tethering switched on is a way to the internet too: ask it for an address when
# there is no internet yet (the desktop version of Ubuntu does this by itself).
if ! ping -c 1 -W 3 archive.ubuntu.com >/dev/null 2>&1; then
    for u in $(usb_ports); do
        has_addr "$u" && continue
        ip link set "$u" up 2>/dev/null || true
        if command -v dhclient >/dev/null 2>&1; then timeout 25 dhclient -1 "$u" >/dev/null 2>&1 || true
        elif command -v dhcpcd >/dev/null 2>&1; then timeout 25 dhcpcd -1 -4 "$u" >/dev/null 2>&1 || true
        elif command -v udhcpc >/dev/null 2>&1; then timeout 25 udhcpc -n -q -i "$u" >/dev/null 2>&1 || true; fi
    done
fi
STEP="1 packages"
echo "Installing what the program needs ..."
if ! { apt-get update -q && apt-get install -y -q python3 python3-tomli iproute2 ethtool avahi-daemon wpasupplicant openssh-client "linux-modules-extra-$(uname -r)"; }; then
    if have_all; then
        echo "No new packages could be fetched (no internet?), but everything the program needs is already here. Going on."
    else
        echo "The installation of packages failed: the computer has no internet. Three ways to give it internet:"
        echo "  - run this script again and type the WiFi name and password exactly (it asks again while the WiFi is not connected)"
        echo "  - a phone on a USB cable with USB tethering (internet sharing) switched on, then run this script again"
        echo "  - a cable from a router into one of the network sockets, wait a minute, then run this script again"; exit 1
    fi
fi

# Without WiFi and without a USB network adapter nothing reaches the web page once the four sockets are taken.
if [ -t 0 ] && [ -z "$(usb_ports)" ] && { [ -z "$WLAN" ] || ! has_addr "$WLAN"; }; then
    echo
    echo "ATTENTION: this computer has no working WiFi and no USB network adapter is plugged in."
    echo "After the installation the four network sockets belong to the Chaos Box, so the laptop would have"
    echo "NO way to open the web page until one of the two is there. (This script can be run again later, also"
    echo "without internet, to set up the WiFi.)"
    printf "Type yes to install anyway, or just press Enter to stop here: "
    read -r GOON
    [ "$GOON" = yes ] || { echo "Stopped. Nothing of the network sockets was changed."; exit 1; }
fi

STEP="2 settings"
echo "2/4 Settings ..."
if [ ! -f "$CONF" ]; then
    # the four wired ports in the order the system numbers them (enp1s0 ... on this computer)
    # (a USB network adapter is the service port and is left out)
    # and so is a port that is only a part of another one (seen on virtual machines)
    set -- $(wired_ports | head -4)
    if [ $# -lt 4 ]; then
        echo "Found only $# wired ports ($*). Write the port names in $CONF by hand and run the script again."
        printf 'PORT_PLC=\nPORT_DEVICES=\nPORT_LOAD=\nPORT_TEST_RECV=\nTOKEN=%s\nPORT=8470\n' \
            "$(python3 -c 'import secrets; print(secrets.token_hex(9))')" > "$CONF"
        chmod 600 "$CONF"
        exit 1
    fi
    cat > "$CONF" <<CONFEOF
# Chaos Box settings. Change a line, then: sudo systemctl restart chaosbox
PORT_PLC=$1
PORT_DEVICES=$2
PORT_LOAD=$3
PORT_TEST_RECV=$4
# the access token is part of the address of the web page
TOKEN=$(python3 -c 'import secrets; print(secrets.token_hex(9))')
PORT=8470
# the service port: a USB network adapter gets this fixed address (see below)
SERVICE_ADDR=192.168.77.1
CONFEOF
    chmod 600 "$CONF"
fi
. "$CONF"
SERVICE_ADDR=${SERVICE_ADDR:-192.168.77.1}
grep -q '^SERVICE_ADDR=' "$CONF" || echo "SERVICE_ADDR=$SERVICE_ADDR" >> "$CONF"
# Service port (Mattias 22 Dec 2026): any USB network adapter plugged into the box gets a fixed address
# and hands the laptop on its cable an address, so the page is always reachable there without WiFi.
# Nothing is routed between this port and any other.
cat > /etc/systemd/network/10-chaosbox-service.network <<NETEOF
[Match]
Type=ether
Property=ID_BUS=usb

[Network]
Address=$SERVICE_ADDR/24
DHCPServer=yes
LinkLocalAddressing=no
ConfigureWithoutCarrier=yes
IPForward=no

[DHCPServer]
PoolOffset=10
PoolSize=20
EmitDNS=no
EmitRouter=no
NETEOF
systemctl enable --now systemd-networkd >/dev/null 2>&1 || echo "Note: systemd-networkd could not be started, so the service port has no address yet."
networkctl reload 2>/dev/null || true
# The box must never go to sleep: a sleeping box breaks the PROFINET link through it. (The desktop version of
# Ubuntu goes to sleep by itself after 20 minutes at the login screen.)
systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target >/dev/null 2>&1 || true
# Where NetworkManager runs the network (desktop version), starting systemd-networkd for the service port must
# not make every start of the computer wait two minutes for a network that systemd-networkd does not have.
if systemctl is-active --quiet NetworkManager 2>/dev/null; then
    systemctl disable --now systemd-networkd-wait-online.service >/dev/null 2>&1 || true
    systemctl mask systemd-networkd-wait-online.service >/dev/null 2>&1 || true
fi
# A firewall that is switched on (it is off on Ubuntu as delivered) must let the web page and the service port through.
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q '^Status: active'; then
    ufw allow "$PORT/tcp" >/dev/null 2>&1 || true
    ufw allow 67/udp >/dev/null 2>&1 || true
    echo "The firewall of this computer is on: the web page (port $PORT) and the service port are let through."
fi
for p in "$PORT_PLC" "$PORT_DEVICES" "$PORT_LOAD" "$PORT_TEST_RECV"; do
    [ -d "/sys/class/net/$p" ] || { echo "Port '$p' in $CONF does not exist."; exit 1; }
done

STEP="3 program and service"
echo "3/4 The program and the service ..."
# The program is copied to $ROOT/versions/<name>, and the text file "current" names the one that runs.
# A new version put in from the web page lands beside it; the one before is kept (see pnlast/system.py).
ROOT=/opt/chaosbox
VER=$(sed -n 's/^VERSION *= *"\(.*\)"/\1/p' "$HERE/pnlast/__init__.py")
NAME="$VER-installed"
mkdir -p "$ROOT/versions" /var/lib/chaosbox/logs /var/lib/chaosbox/state
rm -rf "$ROOT/versions/$NAME"
mkdir "$ROOT/versions/$NAME"
cp -r "$HERE/pnlast" "$HERE/scenarios" "$HERE/pyproject.toml" "$HERE/README.md" "$ROOT/versions/$NAME/"
find "$ROOT/versions/$NAME" -name __pycache__ -prune -exec rm -rf {} +
if [ -f "$ROOT/current" ] && [ "$(cat "$ROOT/current")" != "$NAME" ]; then cp "$ROOT/current" "$ROOT/previous"; fi
echo "$NAME" > "$ROOT/current"
rm -f "$ROOT/pending" "$ROOT/failed"
cat > "$ROOT/start.sh" <<'STARTEOF'
#!/bin/sh
# Starts the current version. A new version that has failed to start twice is taken back
# to the one before it, so a bad update can never leave the box without its web page.
D=${CHAOSBOX_ROOT:-/opt/chaosbox}
cur=$(cat "$D/current")
if [ -f "$D/pending" ]; then
    n=$(( $(cat "$D/pending" 2>/dev/null || echo 0) + 1 ))
    echo "$n" > "$D/pending"
    if [ "$n" -gt 2 ] && [ -f "$D/previous" ] && [ -d "$D/versions/$(cat "$D/previous")" ]; then
        echo "$cur" > "$D/failed"
        cur=$(cat "$D/previous")
        echo "$cur" > "$D/current"
        rm -f "$D/pending" "$D/previous"
    fi
fi
# The four PROFINET ports belong to this program alone: the system must not ask for addresses on them
# (a factory setting with DHCP would otherwise send its questions into the PROFINET network).
N=${CHAOSBOX_NETDIR:-/etc/systemd/network}
if [ -d "$N" ]; then
    printf '[Match]\nName=%s %s %s %s\n\n[Link]\nUnmanaged=yes\n' "$PORT_PLC" "$PORT_DEVICES" "$PORT_LOAD" "$PORT_TEST_RECV" \
        > "$N/05-chaosbox-ports.network.new"
    if ! cmp -s "$N/05-chaosbox-ports.network.new" "$N/05-chaosbox-ports.network"; then
        mv "$N/05-chaosbox-ports.network.new" "$N/05-chaosbox-ports.network"
        networkctl reload 2>/dev/null || true
    else
        rm -f "$N/05-chaosbox-ports.network.new"
    fi
fi
# The same for NetworkManager, which manages the network on the desktop version of Ubuntu: it must leave the
# four ports, the bridge and the service port (a USB network adapter, handled by systemd-networkd) alone.
M=${CHAOSBOX_NMDIR:-/etc/NetworkManager/conf.d}
if [ -d "$M" ]; then
    printf '# written by the Chaos Box at every start\n[keyfile]\nunmanaged-devices=interface-name:%s;interface-name:%s;interface-name:%s;interface-name:%s;interface-name:cbbr0;interface-name:enx*;interface-name:en*u*\n' \
        "$PORT_PLC" "$PORT_DEVICES" "$PORT_LOAD" "$PORT_TEST_RECV" > "$M/10-chaosbox.conf.new"
    if ! cmp -s "$M/10-chaosbox.conf.new" "$M/10-chaosbox.conf"; then
        mv "$M/10-chaosbox.conf.new" "$M/10-chaosbox.conf"
        nmcli general reload 2>/dev/null || true
    else
        rm -f "$M/10-chaosbox.conf.new"
    fi
fi
for p in "$PORT_PLC" "$PORT_DEVICES" "$PORT_LOAD" "$PORT_TEST_RECV"; do
    ip addr flush dev "$p" 2>/dev/null || true
    ip link set "$p" up 2>/dev/null || true
done
cd "$D/versions/$cur" || exit 1
exec /usr/bin/python3 -m pnlast serve --bridge "${PORT_PLC},${PORT_DEVICES}" --adapter "${PORT_LOAD}" \
    --test-ports "${PORT_LOAD},${PORT_TEST_RECV}" "--token=${TOKEN}" --port "${PORT}" \
    --log-dir /var/lib/chaosbox/logs --state-dir /var/lib/chaosbox/state \
    --conf /etc/chaosbox.conf --install-dir "$D" --service-addr "${SERVICE_ADDR:-}"
STARTEOF
chmod 755 "$ROOT/start.sh"
cat > "$UNIT" <<UNITEOF
[Unit]
Description=Chaos Box web page, bridge and disturbances
After=network.target

[Service]
EnvironmentFile=$CONF
Environment=CHAOSBOX_MANAGED=1
ExecStart=/bin/sh $ROOT/start.sh
# whatever happens to the program, no disturbance may stay on the link
ExecStopPost=/bin/sh -c 'for p in \${PORT_PLC} \${PORT_DEVICES}; do tc qdisc del dev \$\$p root 2>/dev/null; tc qdisc del dev \$\$p clsact 2>/dev/null; done; true'
Restart=always
RestartSec=2

[Install]
WantedBy=multi-user.target
UNITEOF
systemctl daemon-reload
systemctl enable chaosbox >/dev/null 2>&1
systemctl restart chaosbox

STEP="4 web page"
echo "4/4 Checking that the web page answers ..."
i=0
until python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:$PORT/', timeout=2)" 2>/dev/null; do
    i=$((i + 1))
    if [ "$i" -gt 15 ]; then
        echo "The web page does not answer. This is what the program says:"
        journalctl -u chaosbox -n 20 --no-pager
        exit 1
    fi
    sleep 1
done

STEP="ready"
echo
echo "READY. The four network sockets now belong to the Chaos Box: a cable from the router in one of them"
echo "no longer gives internet. Open the web page from the laptop in one of these ways:"
echo "  1. Over WiFi (laptop on the same WiFi as the box):"
echo "         http://$(hostname).local:$PORT/?token=$TOKEN"
for a in $(hostname -I); do echo "         http://$a:$PORT/?token=$TOKEN"; done
echo "  2. Without WiFi: plug a USB network adapter into the box and a cable from it to the laptop, then open"
echo "         http://$SERVICE_ADDR:$PORT/"
echo "Then go to the tab Hälsa. Ports: $PORT_PLC towards the PLC, $PORT_DEVICES towards the devices,"
echo "$PORT_LOAD net load and bench loop sender, $PORT_TEST_RECV bench loop receiver."
