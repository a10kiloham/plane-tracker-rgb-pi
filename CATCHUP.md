# CATCHUP — bring an existing instance up to date

One script does everything. These are the commands, from fastest case to
full bootstrap.

## Normal case (machine already has the update script)

```bash
ssh <machine>
sudo bash /home/pi/plane-tracker-rgb-pi/its-a-plane-python/setup/update-machine.sh
```

The script pulls the latest code itself, then reinstalls the systemd unit
(with the `MALLOC_ARENA_MAX=2` memory fix), detects venv vs system python,
installs `ephem`, cleans corrupted `farthest.txt` entries, enables
persistent journald, restarts `plane-tracker`, and verifies the service,
process environment, and web UI. It is idempotent — safe to re-run any time.

## Bootstrap (machine on a version that predates the script)

A plain `git pull` can abort on local changes, so fetch just the script
first and let it handle the rest:

```bash
ssh <machine>
REPO=/home/pi/plane-tracker-rgb-pi
sudo git config --global --add safe.directory $REPO
sudo git -C $REPO fetch
sudo git -C $REPO checkout origin/main -- its-a-plane-python/setup/update-machine.sh
sudo bash $REPO/its-a-plane-python/setup/update-machine.sh
```

(`safe.directory` covers repos owned by a different user than root — e.g.
flight-tracker's root-owned checkout vs the user-owned ones.)

## Remote one-liner (no interactive shell needed)

Run the script from a machine that already has the latest checkout, piping
it over ssh — this avoids the script being rewritten by its own `git pull`
mid-run:

```bash
ssh <machine> 'sudo -n bash -s' < /home/pi/plane-tracker-rgb-pi/its-a-plane-python/setup/update-machine.sh
```

## If the repo lives somewhere else

Pass the repo path as the first argument:

```bash
sudo bash <repo>/its-a-plane-python/setup/update-machine.sh <repo>
```

## Verify afterwards

The script prints its own verification, but to spot-check by hand:

```bash
systemctl is-active plane-tracker                     # "active"
journalctl -u plane-tracker --since "-5 min" -p warning --no-pager   # empty
curl -s -o /dev/null -w "%{http_code}\n" http://localhost/           # 200
```

The web UI port is the `ATC_RELAY_PORT` setting (fleet standard: 80). If 80
doesn't answer, check which port is actually bound: `ss -tlnp | grep python`.
