# Running Flamingo on a server

Why: on the Mac, everything pauses while it sleeps. A small Linux server runs the
recorder, paper loop, watcher and dashboard 24/7. Still paper trading only: no
exchange keys are involved.

The plan keeps the server private: no public ports, no domain. You reach the
dashboard over **Tailscale**, a private network between your own devices, and
you log in to Tailscale with your Apple ID (or Google), protected by its 2FA.

## 1. Get a server (~€5/month)

- Hetzner Cloud, **CX22** (2 vCPU, 4 GB RAM, 40 GB disk) or similar.
- Location: any EU region is fine. Funding carry holds for days, so a few
  milliseconds of distance to Hyperliquid don't matter.
- Image: **Ubuntu 24.04**. Add your SSH key when creating it.
- Disk use: the recorder writes roughly 100-200 MB a day of compressed data.

## 2. Install Tailscale on the server and your devices

On the server:

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
```

Open the login link it prints and sign in (Apple ID works). Install Tailscale on
your Mac and iPhone and sign in with the same account. Then:

```bash
tailscale ip -4        # the server's private address, 100.x.y.z
```

Optional but recommended: in the Tailscale admin console, enable **Tailnet lock**
and **key expiry**, and make sure your Apple ID has two-factor authentication on.

Optional firewall (keeps SSH and Tailscale, blocks everything else):

```bash
sudo ufw allow OpenSSH
sudo ufw allow in on tailscale0
sudo ufw enable
```

## 3. Copy the code and set it up

From your Mac (this copies the repo, without the virtualenv):

```bash
rsync -a --exclude .venv --exclude data --exclude '__pycache__' ~/dev/HFT/ root@<server-ip>:/opt/flamingo/
```

On the server:

```bash
sudo bash /opt/flamingo/deploy/linux/setup.sh
```

This creates a `flamingo` system user, a Python venv, `/etc/flamingo` for secrets,
runs the tests, and installs four systemd services (`flamingo-recorder`,
`flamingo-watcher`, `flamingo-paper`, `flamingo-dashboard`) that start at boot and
restart if they stop. Check them with:

```bash
cd /opt/flamingo && .venv/bin/python -m hlcarry services status
```

## 4. Let your tailnet reach the dashboard

Create `/opt/flamingo/config/local.toml` (owned by `flamingo`):

```toml
[dashboard]
host = "100.x.y.z"          # the server's Tailscale IP from step 2

[auth]
trusted_networks = ["127.0.0.1/32", "::1/128", "100.64.0.0/10"]
```

```bash
sudo chown flamingo:flamingo /opt/flamingo/config/local.toml
sudo systemctl restart flamingo-dashboard
```

Open `http://100.x.y.z:8787` from your Mac or iPhone (with Tailscale on) and click
"Continue". Traffic is encrypted end to end by Tailscale. For an https:// address
instead, run `sudo tailscale serve --bg 8787` and use the `https://<name>.ts.net`
URL it prints (still private to your tailnet).

## 5. Move the paper book over from the Mac (keeps the HYPE trade)

Stop the paper loop on the Mac first so the state doesn't change mid-copy:

```bash
launchctl bootout gui/$(id -u)/com.hlcarry.paper           # on the Mac
rsync -a ~/dev/HFT/data/ root@<server-ip>:/opt/flamingo/data/
```

On the server:

```bash
sudo chown -R flamingo:flamingo /opt/flamingo/data
sudo rm -f /opt/flamingo/data/live.sock
sudo systemctl restart flamingo-paper flamingo-recorder
```

The paper loop picks up `data/paper/state.json`, logs a "resumed" event and books
any funding hours it missed. Once the server looks right, stop the rest on the Mac:

```bash
cd ~/dev/HFT && .venv/bin/python -m hlcarry services uninstall
```

Don't run the paper loop on both machines at once: each would book its own copy.

## 6. Optional: the Ask page

Ask needs an Anthropic API key. On the server it's read from `ANTHROPIC_API_KEY` or
from a file only the `flamingo` user can read:

```bash
sudo install -m 600 -o flamingo -g flamingo /dev/stdin /etc/flamingo/anthropic_key   # paste the key, then Ctrl-D
sudo systemctl restart flamingo-dashboard
```

Never put the key in the repo or in config files.

## Updating

```bash
rsync -a --exclude .venv --exclude data --exclude config/local.toml ~/dev/HFT/ root@<server-ip>:/opt/flamingo/
ssh root@<server-ip> 'chown -R flamingo:flamingo /opt/flamingo && cd /opt/flamingo && .venv/bin/python -m hlcarry services restart'
```
