# Setting up the Protectli VP2420e for PN-Last

The box Mattias ordered (10 Dec 2026): Protectli VP2420e, Intel Celeron J6412, four Intel I225-V
2.5G ports, 8 GB DDR4, 128 GB SATA M.2 SSD, Ubuntu Server 22.04 preinstalled, M.2 WiFi kit, AMI BIOS.
Hardware facts: [Protectli VP2400 hardware overview](https://kb.protectli.com/kb/vp2400-series-hardware-overview/).

## How it is cabled

```
                 WiFi (control: SSH, later the web page)
  Laptop  ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~  VP2420e
  (Profinet-analys on its own                         port 1 (load, no IP) ----> rig switch, free port
   USB card 192.168.1.134)                            port 4 (spare: wired control or home LAN for setup)
```

- **Port 1 = load port.** No IP address at all, so Linux never routes anything else through it.
- **WiFi = control link.** You SSH into the box over WiFi. It never touches the rig network.
- **Port 4** is used once for setup (internet through a home router cable), or as a wired control link
  if WiFi is unreliable.
- The analyzer laptop keeps its own adapter into the rig as today. Nothing changes on the laptop.

Linux names the ports `enp1s0` … `enp4s0`. Find which socket is which by plugging in one cable at a
time and watching `ip -br link` (the plugged port shows UP). This guide calls the load port `enp1s0`.

## 1. First start (with screen and keyboard, about 20 min)

1. Connect HDMI, a USB keyboard, and a cable from **port 4** to a home router with internet.
2. Power on. Log in with the user and password on the sheet that came with the box, then change
   the password: `passwd`.
3. Optional, in the AMI BIOS (press **Del** at power on): set *Restore on AC power loss* to **Power on**,
   so the box starts by itself on the rig. Leave everything else as delivered.
4. Update and install what PN-Last needs:

   ```
   sudo apt update && sudo apt full-upgrade -y
   sudo apt install -y python3.11 git ethtool tcpdump chrony wpasupplicant iw openssh-server
   sudo hostnamectl set-hostname pnlast
   ```

   Ubuntu 22.04's own Python is 3.10; PN-Last works with it too, but 3.11 is installed so `tomllib`
   is built in.

## 2. Network (netplan)

Write `/etc/netplan/60-pnlast.yaml` (`sudo nano /etc/netplan/60-pnlast.yaml`), with your WiFi name and
password, then `sudo chmod 600 /etc/netplan/60-pnlast.yaml && sudo netplan apply`:

```yaml
network:
  version: 2
  ethernets:
    enp1s0:                 # LOAD PORT: up, but no IPv4, no IPv6, no DHCP
      dhcp4: false
      dhcp6: false
      link-local: []
      accept-ra: false
      optional: true
    enp4s0:                 # setup / spare control port: DHCP from a router
      dhcp4: true
      optional: true
  wifis:
    wlp5s0:                 # name from `ip -br link`; may differ
      dhcp4: true
      access-points:
        "YOUR-WIFI":
          password: "YOUR-WIFI-PASSWORD"
```

Check:

```
ip -br addr          # enp1s0 must show no address at all; the WiFi has an address
ip route             # no route may point at enp1s0
```

If other netplan files in `/etc/netplan/` also mention `enp1s0` (for example a DHCP default from the
factory install), remove that part so the load port stays without IP.

## 3. Time

The step log is lined up with the analyzer's log by time. With internet on the WiFi, chrony keeps the
clock right by itself (`chronyc tracking` shows the offset). Set the time zone:
`sudo timedatectl set-timezone Europe/Stockholm`. Each run can also log the offset with
`--ntp pool.ntp.org`.

## 4. Get PN-Last onto the box

The repository is private, so give the box a read-only key:

```
ssh-keygen -t ed25519 -C pnlast-box -N "" -f ~/.ssh/id_ed25519
cat ~/.ssh/id_ed25519.pub
```

Add the printed line on GitHub under **Lindhautomation/pn-last → Settings → Deploy keys → Add deploy key**
(leave *Allow write access* off). Then:

```
git clone git@github.com:Lindhautomation/pn-last.git ~/pn-last
cd ~/pn-last
```

Update later with `git pull`.

## 5. Check the box (5 min)

```
cd ~/pn-last
sudo python3.11 -m unittest discover -s tests -t . -v   # all tests, incl. real sending on a virtual cable
sudo python3.11 -m pnlast adapters                       # note the MAC of enp1s0 (the load port)
sudo ethtool enp1s0                                      # Speed: 100Mb/s or 1000Mb/s once cabled to the rig
```

The veth test prints the small-frame rate the box reaches. 100 Mbit line rate is 148,800 frames/s
with 64-byte frames.

## 6. Start the web page automatically (optional)

So the box is ready as soon as it is powered on, run `pnlast serve` as a service. Replace `<user>`, the
MAC, and pick your own token (it is part of the address you bookmark on the laptop). Create
`/etc/systemd/system/pnlast.service` with `sudo nano`:

```ini
[Unit]
Description=PN-Last web page
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=/home/<user>/pn-last
ExecStart=/usr/bin/python3.11 -m pnlast serve --adapter aa:bb:cc:dd:ee:ff --protect 192.168.1.20 --token CHOOSE-A-TOKEN --log-dir /home/<user>/pn-last/pnlast-logs
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

Then `sudo systemctl daemon-reload && sudo systemctl enable --now pnlast`, and bookmark
`http://pnlast.local:8470/?token=CHOOSE-A-TOKEN` on the laptop. `systemctl status pnlast` shows whether
it runs, `journalctl -u pnlast` its output. Nothing is sent until you press Start on the page.

## 7. First rig test

Before: Profinet-analys running on the laptop as usual, with the felsökningslogg (debug) on.

1. Cable port 1 of the box to a free port on the PROmesh. Leave the WiFi as the only control link.
2. From the laptop: `ssh <user>@pnlast.local` (or the WiFi address the router gave it).
3. Dry run first, nothing is sent:

   ```
   cd ~/pn-last
   python3.11 -m pnlast run scenarios/02-dcp-olosta-namn.toml --dry-run /tmp/dcp.pcap
   ```

4. Real run from the web page (step 6, or start `sudo python3.11 -m pnlast serve --adapter ...
   --protect 192.168.1.20` by hand): pick the scenario, type `rigg`, Start. STOP is always at the top.
   Or from the command line; replace the MAC with the one from step 5, `--protect` is the INspektor's IP:

   ```
   sudo python3.11 -m pnlast run scenarios/02-dcp-olosta-namn.toml \
        --adapter aa:bb:cc:dd:ee:ff --protect 192.168.1.20 --ntp pool.ntp.org
   ```

   Type `rigg` when asked. Stop at any time with **Esc**, **q** or **Ctrl+C** (or `sudo python3.11 -m
   pnlast stop` from a second SSH window).

5. Suggested order for the first day (each takes 6 to 10 min):
   1. `02-dcp-olosta-namn.toml` (DCP 5, 15, 30 frames/s)
   2. `01-udp-genom-inbyggd-switch.toml` (2, 6, 20 % to et200sp)
   3. `04-okand-unicast-flod.toml` (10, 25 %)
   4. `05-multicast.toml` (5, 25 %)
   5. `03-broadcast-arp.toml` (needs `--allow-high`: 1500 ARP/s is above the 1000/s cap)
   6. `06-korta-lasttoppar.toml` (needs `--allow-disruptive`: 5 ms peaks at 60 %)
6. After each run, download the step log and the facit from the Logs list on the web page (or
   `scp <user>@pnlast.local:pn-last/pnlast-logs/* .`), together with the felsökningslogg from the same
   time. Send them to Claude: they become rig tests in Profinet-analys (`tester/riggdata/`).

## Notes for the disturbance box later

- The I225-V supports hardware launch time on its queues, so µs-level timing can be tried in box
  phase 0. If it falls short, the I226 or a PRU/FPGA add-on comes next, behind the same scenarios.
- An inline bridge needs two free ports (for example ports 2 and 3); port 1 stays the load port and the
  WiFi stays the control link.
