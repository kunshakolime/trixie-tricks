# Debian 13 (trixie) apt sources

## Install

Full setup (writes deb822 sources, fetches keys, installs `apt-sources`, runs interactive picker):

```bash
wget -qO /tmp/setup-sources.sh https://raw.githubusercontent.com/kunshakolime/trixie-tricks/main/setups/sources/setup-sources.sh && sudo bash /tmp/setup-sources.sh
```

Or install just `apt-sources`:

```bash
sudo wget -qO /usr/local/bin/apt-sources https://raw.githubusercontent.com/kunshakolime/trixie-tricks/main/setups/sources/apt-sources.sh && sudo chmod +x /usr/local/bin/apt-sources
```

Or from a local clone:

```bash
sudo ./setup-sources.sh
```

## `apt-sources`

```bash
apt-sources                 # interactive checklist
apt-sources list            # show state
apt-sources enable forky    # on
apt-sources disable wine    # off
apt-sources toggle vscode   # flip
```

Works with deb822 (`*.sources`) and one-line (`sources.list`, `*.list`). First change backed up as `<file>.apt-sources.bak`. Run `apt-get update` after.

## Repos

Opt-in repos are written with `Enabled: no`.

| Repo | File | Install |
|---|---|---|
| trixie | `debian.sources` / `sources.list` | base system (skipped if present) |
| forky | `forky.sources`, `forky.pref` | `sudo apt -t forky install <pkg>` |
| google | `google-chrome.sources` | `sudo apt install google-chrome-stable` |
| wine | `wine.sources` | `sudo dpkg --add-architecture i386 && sudo apt install --install-recommends winehq-devel` |
| vscode | `vscode.sources` | `sudo apt install code` |
| firefox | `firefox.sources` | `sudo apt install firefox` |
| virtualbox | `virtualbox.sources` | `sudo apt search virtualbox` |

forky is pinned priority 100 (`/etc/apt/preferences.d/forky`). Signing keys live in `/etc/apt/keyrings/`.

## Manual install (without `setup-sources.sh`)

1. Download the `.sources` file and its keyring:

   ```bash
   # debian (trixie)
   sudo wget -qO /etc/apt/sources.list.d/debian.sources https://raw.githubusercontent.com/kunshakolime/trixie-tricks/main/setups/sources/debian.sources

   # forky (testing, pinned priority 100)
   sudo wget -qO /etc/apt/sources.list.d/forky.sources https://raw.githubusercontent.com/kunshakolime/trixie-tricks/main/setups/sources/forky.sources && sudo wget -qO /etc/apt/preferences.d/forky https://raw.githubusercontent.com/kunshakolime/trixie-tricks/main/setups/sources/forky.pref

   # google-chrome
   sudo mkdir -pm 755 /etc/apt/keyrings && wget -qO- https://dl.google.com/linux/linux_signing_key.pub | sudo gpg --dearmor -o /etc/apt/keyrings/google-chrome.gpg && sudo wget -qO /etc/apt/sources.list.d/google-chrome.sources https://raw.githubusercontent.com/kunshakolime/trixie-tricks/main/setups/sources/google-chrome.sources

   # wine
   sudo mkdir -pm 755 /etc/apt/keyrings && wget -qO- https://dl.winehq.org/wine-builds/winehq.key | sudo gpg --dearmor -o /etc/apt/keyrings/winehq-archive.key && sudo wget -qO /etc/apt/sources.list.d/wine.sources https://raw.githubusercontent.com/kunshakolime/trixie-tricks/main/setups/sources/wine.sources

   # vscode
   sudo mkdir -pm 755 /etc/apt/keyrings && wget -qO- https://packages.microsoft.com/keys/microsoft.asc | sudo gpg --dearmor -o /etc/apt/keyrings/microsoft.gpg && sudo wget -qO /etc/apt/sources.list.d/vscode.sources https://raw.githubusercontent.com/kunshakolime/trixie-tricks/main/setups/sources/vscode.sources

   # firefox
   sudo mkdir -pm 755 /etc/apt/keyrings && sudo wget -qO /etc/apt/keyrings/packages.mozilla.org.asc https://packages.mozilla.org/apt/repo-signing-key.gpg && sudo wget -qO /etc/apt/sources.list.d/firefox.sources https://raw.githubusercontent.com/kunshakolime/trixie-tricks/main/setups/sources/firefox.sources

   # virtualbox
   sudo mkdir -pm 755 /etc/apt/keyrings && wget -qO- https://www.virtualbox.org/download/oracle_vbox_2016.asc | sudo gpg --dearmor -o /etc/apt/keyrings/virtualbox-org.gpg && sudo wget -qO /etc/apt/sources.list.d/virtualbox.sources https://raw.githubusercontent.com/kunshakolime/trixie-tricks/main/setups/sources/virtualbox.sources
   ```

2. Enable it by changing `Enabled: no` to `Enabled: yes` (or removing the `Enabled: no` line).
3. Run `sudo apt update` (and `sudo dpkg --add-architecture i386` first for `wine`), then install.
