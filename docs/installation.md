# Installation

PregDos can run either directly on a workstation with OpenTOPAS installed, or inside the
combined Docker image that contains OpenTOPAS, SLURM, and the Flask webserver.

PregDos requires OpenTOPAS 4.2.3 or newer; 4.3.0 is recommended. Older TOPAS/OpenTOPAS builds are not supported
because they can corrupt multithreaded scorer statistics: scorer `Sum` may become
`NaN`, and `Standard_Deviation` can be silently underestimated.

## Local Workstation Install

Use this mode when the same machine running the PregDos webserver can execute TOPAS directly.
SLURM is not required: if `sbatch` is unavailable, PregDos uses its local FIFO executor.

### Prerequisites

- Linux, running TOPAS locally or through SLURM: this is what PregDos is built and tested for
  in production. macOS, and Windows through WSL2 or Docker, also run it, as a convenience
  (Gunicorn does not run natively on Windows). See "Memory outside Linux" below.
- Python 3.11 or newer. (On RHEL 9 the system `python3` is 3.9 — install the `python3.11`
  AppStream package and build the venv with it.)
- A working OpenTOPAS 4.2.3+ installation (4.3.0 recommended).
- Geant4 data files available to TOPAS.
- `git`, because `dicomexport` is installed from a GitHub tag.

Confirm TOPAS is reachable:

```bash
topas --version
```

If TOPAS is not on `PATH`, set `TOPAS_BIN` to the executable path before starting PregDos.

### Memory outside Linux

On Linux, PregDos fits each local field to the memory the machine has free, by running it on
fewer threads (see "Fewer threads when memory is short" in [usage_webgui.md](usage_webgui.md)).
That is all it does about memory, and outside a production Linux machine it does less:

- **WSL2** is a Linux virtual machine, and PregDos sees only the memory WSL gives it: by
  default half of the Windows machine's. A large study can still run out of it, and when it
  does you are on your own. What helps, in order:
  - give WSL more memory: `memory=` (and `swap=`) under `[wsl2]` in `%UserProfile%\.wslconfig`,
    then `wsl --shutdown`;
  - lower `[scheduler] cpus_per_task`: every thread holds its own copy of the scored grids;
  - score fewer structures per run, and split them over several runs. Each structure a field
    scores costs TOPAS one bit per CT voxel, about 21 MB on a 512×512×658 CT.
- **macOS** reports no free memory PregDos can read, so fields run on every thread asked for.

### Install PregDos

From the repository root:

```bash
python -m venv .venv
. .venv/bin/activate
pip install --upgrade pip
pip install -e .
```

For development and tests:

```bash
pip install -e ".[dev]"
```

The package dependency list installs `dicomexport` from the pinned git dependency in
`pyproject.toml`. If that install fails, check network access and that `git` is available.

### Start The Webserver

```bash
. .venv/bin/activate
pregdos-web
```

Open http://localhost:5000.

`pregdos-web` runs Gunicorn with **one worker and eight request threads**. Use `--workers N`
and `--threads N` to tune concurrency. It keeps the existing configuration and validates the
effective listener, TLS files, and authentication backend before Gunicorn starts. Do not
replace it with a bare `gunicorn pregdos.webserver:app` command, which bypasses those checks.
`GUNICORN_CMD_ARGS` and `gunicorn.conf.py` are intentionally not read by this launcher.
`PREGDOS_DEBUG` no longer enables a debugger; it is ignored with a warning.

### Airgapped Install (No Network At All)

Releases carry an **offline wheelhouse**: one tarball with PregDos, `dicomexport`, and every
dependency, plus `pip`/`setuptools`/`wheel` so a venv can be bootstrapped with no index.

Copy the tarball to the target with `scp` (an "airgapped" host usually still accepts inbound
SSH — it is *outbound* access that is missing), then:

```bash
sha256sum pregdos-<version>-wheelhouse-cp311-manylinux_2_28_x86_64.tar.gz   # vs the release
tar xzf pregdos-<version>-wheelhouse-cp311-manylinux_2_28_x86_64.tar.gz
cd pregdos-<version>-wheelhouse-cp311-manylinux_2_28_x86_64
sha256sum -c sha256sums

sudo python3.11 -m venv /opt/pregdos/venv
sudo /opt/pregdos/venv/bin/pip install --no-index --find-links=wheelhouse \
    --upgrade pip setuptools wheel
sudo /opt/pregdos/venv/bin/pip install --no-index --find-links=wheelhouse pregdos
/opt/pregdos/venv/bin/pip check
/opt/pregdos/venv/bin/python verify_offline_install.py
```

The last step starts the installed Gunicorn server on loopback and renders real pages — the bundled
templates, beam models and CT-number-to-material tables resolve at runtime, so a packaging gap shows up as a
broken page, not an import error. CI runs the same script against the same tarball, in a
container with no network, before the release is published.

Three things reliably go wrong here, all of them cheap to avoid:

- **`--find-links=wheelhouse` is a relative path.** Run the `pip` commands from inside the
  unpacked directory, or pass an absolute path. From anywhere else pip prints
  `Location 'wheelhouse' is ignored: it is either a non-existing path or lacks a specific
  scheme` — a *warning*, several lines above the error it eventually causes — and then fails
  with "No matching distribution found" for whichever package it happened to need first.
- **Upgrade `pip` before installing PregDos.** On RHEL 9, `python3.11 -m venv` bootstraps
  pip 22.3.1 from the `python3.11-pip-wheel` RPM. The wheelhouse ships a current pip; the
  upgrade line above is why the second command can be trusted. Check it really says
  `Successfully installed pip-<new version>` and not `Requirement already satisfied` — the
  latter means the find-links path was wrong and you are still on the RPM's pip.
- **The tarball is target-specific.** Its wheels carry Python ABI and platform tags, so the
  name records what it was built for. On RHEL 9 the system `python3` is 3.9 — install the
  `python3.11` AppStream package and build the venv with that interpreter, not with `python3`.
  It installs *alongside* 3.9 and changes neither `/usr/bin/python3` nor the alternatives
  link, so other services on the host are unaffected. Using the wrong interpreter fails with
  "no matching distribution", which is the intended outcome.

A successful run ends with `pip check` reporting no broken requirements and
`verify_offline_install.py` printing `All checks passed`. Anything less is worth resolving
before configuring the site, because every later symptom looks like a configuration problem.

TOPAS is not included (separate licensing; the site supplies it). Point `topas_bin` at the
local installation via the config file below.

To build the artifact yourself, on a machine that *does* have a network:

```bash
python packaging/build_wheelhouse.py            # defaults to cp311 / manylinux_2_28_x86_64
python packaging/build_wheelhouse.py --python-version 313 --platform manylinux_2_28_x86_64
```

Upgrades follow the same route: rebuild the tarball on the networked machine and copy it over.
Into the existing venv, `--upgrade` is required — `pip install pregdos` treats an
already-installed copy as satisfied and never compares versions, so without it the command
reports "Requirement already satisfied" and leaves the old build running:

```bash
/opt/pregdos/venv/bin/pip install --no-index --find-links=wheelhouse --upgrade pregdos
/opt/pregdos/venv/bin/python verify_offline_install.py
```

`verify_offline_install.py` compares the installed version against the wheel in the tarball,
so a missed upgrade fails the check instead of passing every other one while describing the
wrong build. A site with no path to PyPI has no other way in, so this is the permanent
procedure rather than a first-install special case.

#### TOPAS behind environment modules

Where the site keeps several TOPAS builds and selects one with `module load`, leave
`topas_bin = "topas"` and put the module load in `[scheduler] prologue` (see below). The
prologue runs under `/bin/sh`, where `module` is undefined, so source the module system's init
script first — `/etc/profile.d/modules.sh` for environment-modules, `$MODULESHOME/init/sh`
for Lmod:

```toml
[scheduler]
prologue = """
. /etc/profile.d/modules.sh
module load opentopas/4.2
"""
```

The prologue covers the About page too: the TOPAS and Geant4 versions shown there are
measured by running the binary in `/bin/sh` with the prologue applied, so what the provenance
table reports is the toolchain the jobs will actually use. `ldd` runs in that shell as well,
which is what lets Geant4 be identified at all — it resolves against the `LD_LIBRARY_PATH` the
module sets.

One check is not covered, and it is worth knowing about: the `TOPAS_G4_DATA_DIR` pre-flight
reads the *web process's* environment directly. At a modules site that variable is set inside
the prologue shell, so the pre-flight sees nothing and silently never fires — it cannot raise
a false alarm, but it cannot catch a broken Geant4 data directory either. Until that is fixed,
loading the module in the service environment as well (in the systemd unit or a wrapper) is
what makes that particular check meaningful.

#### Choosing a port, and TLS

PregDos listens on `0.0.0.0:5000` by default. Where the host already runs something there —
or where a reverse proxy should be the only way in — set it in the config file:

```toml
[server]
host = "127.0.0.1"
port = 8080
```

`pregdos-web --host ADDR --port N` overrides the file for one invocation, the same way
`--config` overrides `$PREGDOS_CONFIG`.

Gunicorn can terminate TLS directly, without requiring nginx:

```toml
[server]
ssl_cert = "/etc/pregdos/cert.pem"
ssl_key  = "/etc/pregdos/key.pem"
```

Both keys or neither — setting one is a startup error rather than a quiet fall back to plain
HTTP. TLS handshakes run in request threads and time out after five seconds once data arrives.
A completely silent TCP connection is deferred and closed by Gunicorn's initial-data and
keepalive timers (about seven seconds). Subsequent socket reads and writes time out after
120 seconds, including plain HTTP. These are I/O limits, not total request deadlines:
large uploads and streamed downloads can run longer while making progress. The worker
watchdog and graceful shutdown allowance are also 120 seconds, with different purposes:
the watchdog detects a stalled worker process, and shutdown allows in-flight requests to finish.

There is no aggregate upload byte limit: studies larger than 100 MB are supported. Folder
uploads allow up to 20,000 multipart parts (files plus form controls); ZIP uploads count as
one file part. Provide temporary disk space for uploaded files as well as the study directory.
If a site adds nginx, its upload-size limit and request/response buffering must be configured
for these large transfers; nginx is not included or required by the wheelhouse.

A self-signed certificate works and is generated in one line:

```bash
sudo openssl req -x509 -newkey rsa:4096 -nodes -days 825 \
    -keyout /etc/pregdos/key.pem -out /etc/pregdos/cert.pem \
    -subj "/CN=$(hostname -f)" \
    -addext "subjectAltName=DNS:$(hostname -f),DNS:$(hostname -s),IP:$(hostname -I | awk '{print $1}')"
sudo chmod 0600 /etc/pregdos/key.pem
```

`-addext subjectAltName` is not optional. Browsers have ignored the Common Name since 2017 and
reject a certificate without a matching SAN outright (`ERR_CERT_COMMON_NAME_INVALID`) rather
than offering the usual "proceed anyway" — so a CN-only certificate fails in a way that looks
like a server fault. List every name users will type, including the bare hostname and the IP.

TLS provides encryption on the wire. [Authentication](#authentication) is optional and off
by default, so anyone who can reach a default install can read every study on the server. The two are checked
together at startup: turning a login on over plain HTTP on a non-loopback address is refused.
A self-signed certificate also
shows every user a browser warning, which trains exactly the wrong reflex for a clinical tool;
if the site has its own CA, a certificate from it costs the same to install and avoids that.

Remember the host firewall: `sudo firewall-cmd --add-port=8080/tcp` (add `--permanent`, then
`--reload`, once the port is settled).

### Authentication

**Off by default.** PregDos has always served without a login, and on a single-user
workstation or inside the container that is still the right setting. It stops being right the
moment a shared host holds studies that are not anonymized: without `[auth]`, anyone who can
reach the port can read every study, download the DICOM, and delete studies.

Turning it on is two lines — but they are not sufficient on their own, and the server will
tell you so rather than start:

```toml
[auth]
method = "file"
```

`[server] host` defaults to `0.0.0.0`, and PregDos refuses to put a password form on a
non-loopback address in clear. So a working configuration also says how the password is
protected on the wire. Pick one:

```toml
# (a) TLS on this server — see "Serving over HTTPS" above.
[server]
ssl_cert = "/etc/pki/tls/certs/pregdos.crt"
ssl_key  = "/etc/pki/tls/private/pregdos.key"

[auth]
method = "file"
```

```toml
# (b) Bind loopback only, and put a reverse proxy in front. Nothing off-host reaches the port.
[server]
host = "127.0.0.1"

[auth]
method = "file"
```

```toml
# (c) A proxy already terminates TLS ahead of this port. You are asserting that; PregDos
#     cannot check it, which is why it is an explicit opt-out and not a default.
[auth]
method = "file"
allow_insecure_http = true
```

Then create an account — the server also refuses to start with `method = "file"` and no
accounts in the password file. Set `password_file` explicitly first; see
[Creating accounts](#creating-accounts-file-method) below for why that matters.

```bash
sudo -u pregdos pregdos-passwd add nbassler
```

The examples below show only the `[auth]` block; each still needs one of (a), (b) or (c).

#### Signing in with the site's Samba (`method = "smb"`)

Where the host already runs Samba, this is usually the right choice: people sign in with the
password they already use for the file shares, so there is no new credential and nothing for
anyone else to administer.

```toml
[auth]
method = "smb"
smb_server = "localhost"
smb_share = "users"
```

**Naming the share is mandatory, and it is the security-relevant part.** PregDos authenticates
by doing an SMB session setup against that share. `IPC$` would be the convenient choice and is
the wrong one: it carries no `valid users`, so it admits every account in the password
database — and on a standalone server an anonymous session setup against it can succeed
outright. Point `smb_share` at a real share whose `valid users` already lists the people who
should reach PregDos, and Samba's own access control becomes PregDos's, with nothing to
maintain in two places. There is no default; the server refuses to start without one, and it
refuses `IPC$` by name (in any case) rather than only warning about it here.

The cost of that, stated plainly: **renaming that share in `smb.conf` breaks sign-in.** It is
reported as a backend failure naming the share, never as a wrong password, so the journal will
say what happened.

Verify before you enable it — as an ordinary user, not root, since that is how the service
runs. A wrong password **must** fail:

```bash
printf 'username = USER\npassword = deliberately-wrong\n' \
  | smbclient //localhost/users -A /dev/stdin -m SMB3 --use-kerberos=off -c quit ; echo "exit=$?"
```

If that *succeeds*, guest mapping is reachable and the share is not safe to authenticate
against. Check `map to guest` in `smb.conf`.

What PregDos does with each outcome:

| Samba says | PregDos reports |
| --- | --- |
| exit 0 | signed in |
| `NT_STATUS_LOGON_FAILURE` | "Incorrect username or password" — the same for a wrong password and an unknown account, so the form cannot be used to enumerate who exists |
| `NT_STATUS_ACCESS_DENIED` | "Your password is correct, but this account is not authorised" — the password was right and the *share* refused, usually a missing group membership |
| `NT_STATUS_BAD_NETWORK_NAME`, `CONNECTION_REFUSED`, a timeout | "Sign-in is temporarily unavailable", logged at ERROR — never reported as a wrong password |
| anonymous fallback | refused, whatever the exit code |

Tell users which password on the form itself, with `login_hint`:

```toml
login_hint = "Brug dit Samba-kodeord — det samme som til fildrevene, ikke din PC-adgangskode."
```

#### Creating accounts (file method)

`method = "file"` keeps accounts in a file PregDos owns, holding scrypt hashes.

**Set `password_file` explicitly before creating the first account**, and put the whole block
in before you run anything:

```toml
[auth]
method = "file"
password_file = "/var/lib/pregdos/users"
```

The default is `$STATE_DIRECTORY/users`, and systemd exports `$STATE_DIRECTORY` to the
*service* only — never to your shell. So without an explicit path, `pregdos-passwd` would
resolve somewhere the server does not read. It refuses rather than guessing, but naming the
path up front avoids the question entirely.

Manage accounts with `pregdos-passwd`, run **as the account the web service runs as** so the
file it creates is owned by the process that has to read it:

```bash
sudo -u pregdos /opt/pregdos/venv/bin/pregdos-passwd \
     --config /etc/pregdos/config.toml add nbassler       # prompts twice, no echo
sudo -u pregdos /opt/pregdos/venv/bin/pregdos-passwd --config /etc/pregdos/config.toml list
```

`add` on an existing account changes its password. The file must stay mode 0600; PregDos
refuses to read it otherwise.

On Windows, run the server under WSL2 or Docker and store the password file and session
key in the Linux filesystem, where the same 0600 permission checks apply.

**Order matters.** Create the first account *before* restarting with `[auth]` enabled: with
the method set and no accounts present, the server refuses to start rather than come up with
nobody able to sign in.

Deleting the last remaining account is refused, because it would leave a running server that
nobody can sign in to. Turn `[auth]` off instead if that is what you want.

#### Who may sign in

`allow_users` is a *narrowing* filter and is empty by default, which means every account in
the password file may sign in. Set it only to admit fewer than that:

```toml
[auth]
method = "file"
allow_users = ["nbassler", "oncall"]
```

Setting `allow_users` while `method = "none"` is a startup error: it would enforce nothing,
and an admin who wrote it would have every reason to believe the server was protected.

#### What a login does and does not buy

**Authentication is not segregation.** Everyone who signs in sees every study and every
patient — PregDos has no per-user ownership of studies. What a login buys is keeping strangers
out, and, together with the audit log, a record of who saw what. If the department needs
per-user separation, that is a different feature and it does not exist yet.

The audit trail goes to the journal, one line per action:

```bash
journalctl -u pregdos | grep audit
```

```text
audit action=login.ok user=nbassler ip=10.0.4.17
audit action=login.denied user=jdoe reason=bad-credentials ip=10.0.4.99
audit action=study.delete user=nbassler study=PAT_0012 runs_cancelled=2
audit action=download.archive user=nbassler study=PAT_0012 run=run_20260911_101316 files=214
```

Two things about that log that are easy to miss:

- **It contains PHI.** Study names come from the uploaded folder or ZIP, so with
  non-anonymized data they are patient names or record numbers. There is no way to record who
  downloaded patient X's data without naming X. Protect and retain the journal under the same
  policy as the studies root.
- **The journal may be volatile.** `Storage=auto` keeps nothing across a reboot unless
  `/var/log/journal` exists. Check with `test -d /var/log/journal && journalctl --disk-usage`;
  if it is missing, `sudo mkdir -p /var/log/journal && sudo systemctl restart systemd-journald`.

#### TLS is not optional once there is a login

A password typed into a form that crosses the network in clear is worse than no login at all.
PregDos therefore **refuses to start** with `[auth]` enabled on a non-loopback address with no
TLS configured. Three ways to satisfy it:

- set `[server] ssl_cert` and `ssl_key` (see [Choosing a port, and TLS](#choosing-a-port-and-tls));
- bind `host = "127.0.0.1"` and let a reverse proxy be the only way in;
- set `[auth] allow_insecure_http = true`, which is correct **only** where a proxy already
  terminates TLS ahead of this port.

The check is repeated against whatever `--host` actually binds, so a loopback config launched
with `--host 0.0.0.0` is refused too.

#### Sessions

A sign-in lasts `session_hours` (12 by default) and is dropped after `idle_minutes` (60) with
no activity; `idle_minutes = 0` disables the idle timeout. The 5-second task-page poller
deliberately does *not* count as activity, so a screen left unattended still times out — a
task page left open overnight will show the login form in the morning rather than the run.

Sessions survive a restart, because the signing key is persisted (see
[Useful Environment Variables](#useful-environment-variables)).

There is **no login rate limiter**, on purpose: an in-process counter is worthless across the
worker processes of a WSGI server, and a half-working one is worse than none. Failed sign-ins
are delayed slightly and recorded in the journal.

### Configuration File

For anything beyond a developer laptop, settings belong in a TOML file rather than in
environment variables. PregDos reads, lowest precedence first:

1. `/etc/pregdos/config.toml`
2. `$XDG_CONFIG_HOME/pregdos/config.toml` (falling back to `~/.config`)
3. the environment

Those two files **merge per key**. `pregdos-web --config PATH` or `$PREGDOS_CONFIG` instead
**replaces** both, so one deliberate file is the whole story; `--config` wins if both are given.
Environment variables beat every file, so the container and the tables below keep working
unchanged.

An annotated example with every key, its default, and when to change it ships inside the
package. Copy it and edit:

```bash
python -c 'from pregdos import config; print(config.example_text())' \
    | sudo tee /etc/pregdos/config.toml
```

An unknown key, an unknown section or a wrong type is a startup error naming the file and the
key — a typo never silently does nothing. `pregdos-web --config PATH` validates before binding
a port, so a bad file fails immediately rather than on whichever page first reads it.

`pregdos-web --config PATH` and `PREGDOS_CONFIG` both work with the Gunicorn launcher.
The shipped systemd unit uses the environment variable and keeps the same `pregdos-web`
command, so an offline package upgrade requires no new service command or proxy.

The sections are `[paths]` (`work_dir`, `topas_bin`, `dicomexport`, `dicomexport_timeout`,
`dicomexport_config_dir`), `[scheduler]` (see below), `[server]` (`host`, `port`, `ssl_cert`,
`ssl_key`), `[auth]` (see [Authentication](#authentication)), `[network]` (`update_check`),
`[conversion]` (`spot_mode`; see [Spot mode](#spot-mode)), and `[export]`
(`let_dose_threshold`; see [LET in the RTDOSE export](usage_webgui.md#let-in-the-rtdose-export)).

#### The site's dicomexport data

dicomexport reads a site's beam models, CT-number-to-material tables, range shifters and
material definitions from one **configuration directory**:

```text
<dir>/
  beam_models/*.csv
  ct_to_material/*.txt
  range_shifters.csv
  materials.txt
```

The setup page offers the beam models and tables from it, and the materials `materials.txt`
defines (its TOPAS `Ma/<name>/` lines) for material overrides. Adding a file or a material there
makes it selectable; nothing in PregDos needs to change.

Without one, dicomexport uses the examples it ships with: DCPT's beam models and range shifters
from four centres. These are examples, not this site's calibration. Create the site's directory
once, then replace the examples in it with the site's own data:

```bash
sudo dicomexport --init-config /etc/dicomexport
```

`--init-config` never overwrites a file, so re-running it after a dicomexport upgrade only adds
newly shipped files. The copy holds both DCPT beam models; PregDos always names the beam model
with `-b`, so that is not ambiguous for PregDos. Then point PregDos at the directory:

```toml
[paths]
dicomexport_config_dir = "/etc/dicomexport"
```

The path must be absolute. PregDos passes it as `--config-dir` on every call, and passes the
shipped examples' directory when the key is unset. dicomexport therefore never searches
`$DICOMEXPORT_CONFIG_DIR`, `~/.config/dicomexport` or `/etc/dicomexport` on its own. On a shared
host those may belong to another installation, and a run could otherwise use another site's
range shifters without anything on the page saying so.

If `[paths] dicomexport` names a different dicomexport installation from the one PregDos imports,
set `dicomexport_config_dir` as well: the shipped examples PregDos falls back to are those of its
own installation.

#### Spot mode

`[conversion] spot_mode` sets how dicomexport lays out each field for TOPAS:

- **`sources`** (the default): one TOPAS source per spot. Each field runs as 10 identical
  batches, each with a tenth of every spot's protons. The dose is the sum of the batches, and its
  statistical uncertainty is the spread between them (batch means). The progress bar counts
  batches.
- **`timefeature`**: one Geant4 run per spot, stepping one source through the spots, as PregDos
  did before dicomexport 2.0. Keep it for cross-checking sources mode. The progress bar counts
  spots, weighted by their protons.

```toml
[conversion]
spot_mode = "timefeature"
```

Both modes give the same dose. On the head phantom (field 1, 20 000 primaries, 12 threads) they
agreed within 1 σ for the CTV, a brain-stem dose and the whole-body neutron dose equivalent, and
sources mode took 645 s against 991 s.

The uncertainty differs between the modes, and only batch means is a fair one. TOPAS's own
`Standard_Deviation` treats every event as an equal sample. In time-feature mode an event is one
proton, and the spread between spots counts as noise, so the reported uncertainty is about twice
batch means in-field. In sources mode an event holds one proton from every spot still firing, and
the first events of a run carry far more spots than the last; TOPAS's figure there was 3 to 26
times too large, at any statistics. PregDos therefore never uses it in sources mode.

**Single batch.** In sources mode the setup page offers **Single batch (no error bars)**: each
field runs as one batch, which is quicker, and its results have no statistical uncertainty. It is for checking a
setup, not for reporting a dose.

**Enough primaries.** Spot weights are rounded per batch, so a batched field needs enough
primaries: PregDos warns after conversion when a field gets fewer than 3 protons per spot per
batch, the lowest tested. For a field of 659 spots that is about 20 000 primaries.

Each field's TOPAS input records its mode and layout in its header, so results are always read
correctly, whatever the setting is now.

#### Airgapped sites

Set `update_check = false` under `[network]`. `/about` otherwise asks api.github.com whether a
newer PregDos exists, which on an isolated node can only ever time out.

#### Submitting into a site SLURM

When SLURM is already running on the node as a host service, install PregDos natively (not the
`pregdos-slurm` container, which brings its own scheduler and would double-book the CPUs) and
point `[scheduler]` at the site's queue:

```toml
[scheduler]
partition = "clinical"
cpus_per_task = 16
submit_as_user = ""
prologue = """
. /etc/profile.d/modules.sh
module load topas/4.3.0
"""
```

- **Every string is optional**, and empty means the `sbatch` flag is omitted entirely — so
  `partition`, `account`, `qos`, `walltime` and `memory` left unset let SLURM apply its own
  site defaults. Set one only when this site needs something else.
- **The partition is chosen per run**, when the run is submitted, from the partitions `sinfo`
  lists for the submitting account. `partition` is only preselected, and empty preselects
  SLURM's default. `partitions = ["clinical", "short"]` limits the list, e.g. to keep a shared
  cluster's research queues out. If `sinfo` is missing, fails or takes longer than 5 s, the run
  goes to `partition` (or SLURM's default) as before.
- **`cpus_per_task` matters.** Left at `0`, PregDos requests as many CPUs as the machine
  running the *web* process reports. If the partition offers fewer, SLURM rejects every field
  job at submit. The single-threaded structure-mask pre-pass always asks for 1 regardless.
  On a single-node cluster, note that it also decides how many fields run at once: with
  `OverSubscribe=NO`, half the cores per task means two fields in parallel and a machine that
  stays responsive for the web process, which is not itself under SLURM's control.
- **Make SLURM report the node's memory correctly.** TOPAS memory grows with the CT, the
  scored grids and the thread count, and a large study can need tens of GB. PregDos can only
  size a job to the node if SLURM knows what the node has. Check with
  `scontrol show node <name> | grep -E 'RealMemory|CfgTRES'`: `RealMemory` should be close to
  the installed RAM. A SLURM whose `RealMemory` was never set advertises 1 MB
  (`TRES=...,mem=1M`), and then *any* `--mem` is rejected at submit as "Requested node
  configuration is not available", even on a host with 128 GB free. To fix it, run
  `slurmd -C` on the node, copy the `RealMemory=` value it prints into that node's `NodeName=`
  line in `slurm.conf` (leave a few GB for the OS and the web process), and run
  `scontrol reconfigure`. Until then, leave `memory` empty: with `DefMemPerNode=UNLIMITED`
  nothing is enforced anyway.
- **On `SelectTypeParameters=CR_CPU_Memory` clusters, an empty `memory` ties a job's memory to
  its CPU count** (`DefMemPerCPU` × CPUs). The structure-mask pre-pass asks for one CPU, so it
  gets one CPU's worth of memory and is the first job to be OOM-killed (#173). On such a
  cluster, set `memory` to what a field needs. It applies to every job, the pre-pass included.
- **`memory` also sets how many threads a field gets.** PregDos estimates each field's memory
  and lowers its thread count, and its `--cpus-per-task`, until the estimate fits `memory`
  (#175). With `memory` empty, it cannot, and a field gets `cpus_per_task` threads whatever it
  needs. See "Fewer threads when memory is short" in [usage_webgui.md](usage_webgui.md).
- **`submit_as_user = ""`** stops PregDos dropping privileges to a `slurm` account. The default
  `"auto"` is for the shipped container, which runs as root; a site install submits as its own
  service account.
- **`prologue`** is shell source run before TOPAS, for sites where TOPAS lives behind
  environment modules — `PATH` alone is not enough, TOPAS also needs its Geant4 data and
  `LD_LIBRARY_PATH`. It runs under `/bin/sh`, where `module` is undefined, so source the module
  init first. It applies to **both** backends, because PregDos falls back to local execution
  whenever `sbatch` is off `PATH`; note that the local backend discards stderr, so a *failing*
  prologue is visible in `slurm-%j.out` but silent locally.

Because `prologue` is executed by the shell that runs TOPAS, `/etc/pregdos/config.toml` must be
owned by root and not writable by anyone else (`0644`).

> On a **multi-node** cluster `work_dir` must be on shared storage. `sbatch --chdir` resolves on
> the compute node, so a node-local path means every field starts in a directory that is empty
> or absent and dies immediately.

### Useful Environment Variables

Environment variables override the config file. Set these before running `pregdos-web`:

| Variable | Default | Meaning |
| --- | --- | --- |
| `PREGDOS_WORK_DIR` | `/var/tmp/pregdos` | Root directory for uploaded studies and generated runs. Keep it on **persistent disk** — never `/tmp`, which is usually a RAM-backed tmpfs that is wiped on reboot and steals memory from the TOPAS workers. `/var/tmp` persists across reboots and its contents are auto-reaped after ~30 days (see the retention drop-in below). |
| `TOPAS_BIN` | `topas` | TOPAS executable used by local runs and version checks. |
| `PREGDOS_DICOMEXPORT_CONFIG_DIR` | the shipped examples | The site's dicomexport configuration directory, as `[paths] dicomexport_config_dir`. Must be absolute. See [The site's dicomexport data](#the-sites-dicomexport-data). |
| `PREGDOS_EXECUTOR` | `auto` | `auto`, `local`, or `slurm`. `auto` uses SLURM when `sbatch` exists, otherwise local execution. |
| `PREGDOS_SECRET_KEY` | see below | Flask session signing key. Usually you do not need to set it: `pregdos-web` generates one at `$STATE_DIRECTORY/secret_key` (`/var/lib/pregdos/secret_key` under the shipped systemd unit) on first start, mode 0600, and reuses it forever after. Set this variable only where there is no persistent state directory — the container being the case it exists for. |
| `PREGDOS_DEBUG` | ignored | Legacy flag; Gunicorn never exposes the Flask debugger. |

Example local setup:

```bash
export PREGDOS_WORK_DIR="$PWD/.pregdos_uploads"
export TOPAS_BIN=/opt/OpenTOPAS/bin/topas
export PREGDOS_EXECUTOR=local
pregdos-web
```

No secret key is set there on purpose: `pregdos-web` writes one to
`${XDG_STATE_HOME:-~/.local/state}/pregdos/secret_key` on first start and reads it back on
every later start. That matters because a key that changes per process invalidates every
signed cookie on restart — flash messages disappear, and under a multi-process WSGI server
each worker would reject the other workers' cookies. PregDos refuses to use a key file that
other accounts can read.

## Docker Install

The published image is the simplest way to run the full stack:

```bash
docker pull ghcr.io/eurados/pregdos:latest-topas4.3.0
docker run --rm -it --hostname localhost -p 5000:5000 ghcr.io/eurados/pregdos:latest-topas4.3.0
```

Open http://localhost:5000.

The container includes OpenTOPAS, Geant4 data, a single-node SLURM setup, and PregDos. Job
working directories and logs live inside the container unless you mount a host volume.

To persist uploaded studies and generated runs:

```bash
mkdir -p "$PWD/pregdos_uploads"
docker run --rm -it --hostname localhost -p 5000:5000 \
  -v "$PWD/pregdos_uploads:/home/slurm/pregdos_uploads" \
  -e PREGDOS_WORK_DIR=/home/slurm/pregdos_uploads \
  ghcr.io/eurados/pregdos:latest-topas4.3.0
```

To use the site's own beam models, tables and range shifters rather than the examples shipped
with dicomexport, keep them in a host directory and mount it. Create the directory once with
the container's own dicomexport, then replace the examples in it with the site's data:

```bash
mkdir -p "$PWD/dicomexport_config"
docker run --rm --entrypoint dicomexport \
  -v "$PWD/dicomexport_config:/etc/dicomexport" \
  ghcr.io/eurados/pregdos:latest-topas4.3.0 --init-config /etc/dicomexport

docker run --rm -it --hostname localhost -p 5000:5000 \
  -v "$PWD/dicomexport_config:/etc/dicomexport:ro" \
  -e PREGDOS_DICOMEXPORT_CONFIG_DIR=/etc/dicomexport \
  ghcr.io/eurados/pregdos:latest-topas4.3.0
```

See [The site's dicomexport data](#the-sites-dicomexport-data).

### Shared / multi-user deployment

PregDos runs as a single server process that many staff reach over the intranet; every user
shares one studies root. For such a deployment, point `PREGDOS_WORK_DIR` at a large,
persistent, non-tmpfs location owned by the account that runs the server, for example:

```bash
sudo install -d -o "$USER" -g "$USER" -m 700 /srv/pregdos   # or /var/lib/pregdos
export PREGDOS_WORK_DIR=/srv/pregdos
```

No dedicated `pregdos` system user is required — reuse the account that launches the server.
PregDos creates the directory `0700` when it makes it itself; pre-create it with your own
permissions (e.g. group-shared `0770`) if several accounts must share the tree, and PregDos
will leave those permissions untouched.

### Run retention

Runs are transient — results must be downloaded off the server (reports, or the **Full run
(ZIP)** archive on a run's page). The default `/var/tmp/pregdos` is already auto-reaped by
the distro's `systemd-tmpfiles` policy (~30 days on Debian). To make the policy explicit, or
when `PREGDOS_WORK_DIR` points elsewhere, install a `systemd-tmpfiles` drop-in. Write it
directly (this does not depend on the source tree, so it works for a `pip` install too;
change the path if you set `PREGDOS_WORK_DIR`, and the `30d` age for a different retention):

```bash
# Type Path             Mode UID GID Age
echo 'e /var/tmp/pregdos - - - 30d' | sudo tee /etc/tmpfiles.d/pregdos.conf
sudo systemd-tmpfiles --clean
```

A fuller, commented version of this file lives at `packaging/tmpfiles.d/pregdos.conf` in the
PregDos source tree.

The web UI tells users how many days a run is kept; keep that in sync with
`RUN_RETENTION_DAYS` in `pregdos/webserver.py` and the drop-in's age field.

## Build The Docker Image From Source

The combined PregDos image reuses a pre-built OpenTOPAS base image.

First build the OpenTOPAS base (4.3.0; `docker/opentopas/4.2.3/` builds 4.2.3):

```bash
docker build -t pregdos-base-opentopas-v4.3.0 -f docker/opentopas/4.3.0/Dockerfile .
```

Then build the combined image:

```bash
docker build -t pregdos -f docker/pregdos/Dockerfile .
```

If you built or named a different supported OpenTOPAS base image, pass it through
`OPENTOPAS_IMAGE`:

```bash
docker build -t pregdos -f docker/pregdos/Dockerfile . \
  --build-arg OPENTOPAS_IMAGE=pregdos-base-opentopas-v4.2.3
```

Run the locally built image:

```bash
docker run --rm -it --hostname localhost -p 5000:5000 pregdos
```

See [`docker/pregdos/README.md`](https://github.com/Eurados/pregdos/blob/main/docker/pregdos/README.md) for lower-level Docker build
details.
