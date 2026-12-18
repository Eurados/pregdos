# PregDos

[![CI](https://github.com/Eurados/pregdos/actions/workflows/ci.yml/badge.svg)](https://github.com/Eurados/pregdos/actions/workflows/ci.yml)
[![Docker](https://github.com/Eurados/pregdos/actions/workflows/docker-pregdos.yml/badge.svg)](https://github.com/Eurados/pregdos/actions/workflows/docker-pregdos.yml)
[![Dependabot](https://img.shields.io/badge/dependabot-enabled-025E8C?logo=dependabot)](https://github.com/Eurados/pregdos/security/dependabot)

A tool for calculating dose to a fetus in proton therapy.
Converts DICOM RT plans to [OpenTOPAS](https://github.com/OpenTOPAS/OpenTOPAS)
Monte Carlo input files and runs them locally or as SLURM jobs.

<table>
  <tr>
    <td><img alt="PregDos upload page" src="https://github.com/user-attachments/assets/22f3f24e-62b6-43ca-b341-69f2e1588dc0" /></td>
    <td><img alt="PregDos task list" src="https://github.com/user-attachments/assets/f4741bcf-0546-46a6-8c53-3038208adc1b" /></td>
  </tr>
  <tr>
    <td><img alt="PregDos scorer results" src="https://github.com/user-attachments/assets/4d014c03-303c-4415-831d-56ff1eee3963" /></td>
    <td><img alt="PregDos PDF report" src="https://github.com/user-attachments/assets/95258f2a-c256-4a44-898f-943a10be5a34" /></td>
  </tr>
</table>


> Still under development — not ready for use.

## What it does

1. Upload a DICOM study (CT, RTSTRUCT, RTPLAN, and RTDOSE) via the web UI
2. Select which structures to include
3. Convert to TOPAS input files
4. Run TOPAS locally or via SLURM (job scheduling)
5. Post-process and display absorbed dose/equivalent dose per structure
6. Export the simulated dose cubes as RTDOSE — one per field plus the summed plan dose,
   built from the study's own clinical RTDOSE as a template so a TPS will import them

## Structure dose and normalization

PregDos reports physical dose/equivalent dose per RT structure, using the native CT voxel
grid and a TOPAS mask pre-pass. The details live in
[docs/normalization.md](docs/normalization.md).

## Documentation

The user and administrator documentation lives in [docs/](docs/index.md) and is published at
<https://eurados.github.io/pregdos/>. To build it locally with [Zensical](https://zensical.org):

```bash
pip install ".[docs]"
zensical serve -f mkdocs.yml    # or: zensical build --strict -f mkdocs.yml
```

## Running the webserver locally (development)

Requires Python 3.11 or newer on Linux/macOS (Windows: WSL2 or Docker).
To run simulations, also install OpenTOPAS 4.2.3 or newer (4.3.0 recommended);
see the [installation guide](docs/installation.md#local-workstation-install).

```bash
pip install -e ".[dev]"
pregdos-web
```

Then open http://localhost:5000 in a browser.

The execution backend defaults to SLURM when `sbatch` is on `PATH`, and local execution
otherwise. The [configuration file](docs/installation.md#configuration-file) can select it
explicitly.

Authentication is off by default, and the server listens on all interfaces. Optional
password-file and Samba authentication are described in the
[authentication setup guide](docs/installation.md#authentication), including TLS requirements.
All signed-in users share access to all studies.

The Flask session signing key is generated on first start and reused across restarts.
`[auth] secret_key_file` selects its location; otherwise it lives under `$STATE_DIRECTORY`
(set to `/var/lib/pregdos` by the shipped systemd service), or
`${XDG_STATE_HOME:-~/.local/state}/pregdos/secret_key` outside systemd. Files are created with
mode 0600 in the Linux/macOS filesystem (including WSL2). Use `PREGDOS_SECRET_KEY` to supply
the key through the environment, or persist the state directory when recreating containers.
`pregdos-web` runs Gunicorn with one worker and eight request threads; it provisions the
key and validates the listener before starting. Existing `[server]` host/port/TLS settings
and `--config`, `--host`, and `--port` flags continue to work.

See the [web UI guide](docs/usage_webgui.md) for the complete workflow.

## Running tests

```bash
pytest
```

## Running as Docker

Pre-built images are published to the GitHub Container Registry and work on
Linux, macOS, and Windows 10/11 (via Docker Desktop + WSL2) — no compilation needed.

```bash
docker pull ghcr.io/eurados/pregdos:latest-topas4.3.0
docker run --rm -it --hostname localhost -p 5000:5000 ghcr.io/eurados/pregdos:latest-topas4.3.0
```

Then open http://localhost:5000 in a browser.

PregDos requires OpenTOPAS 4.2.3 or newer; 4.3.0 is recommended. Older TOPAS/OpenTOPAS builds are not supported
because older multithreaded scorer statistics can be corrupted (issue #49).

| Tag | OpenTOPAS | Geant4 |
|-----|-----------|--------|
| `latest-topas4.3.0` | v4.3.0 | 11.4.2 |
| `latest-topas4.2.3` | v4.2.3 | 11.3.2 |

For release-pinned tags (e.g. `v0.8.0-topas4.3.0`) see the
[Packages](https://github.com/Eurados/pregdos/pkgs/container/pregdos) page. Pin one for
anything you need to reproduce later; `latest-topas4.3.0` moves.

### Building from source

The full production image (OpenTOPAS + SLURM + webserver) requires building
in two steps. See [docker/pregdos/README.md](docker/pregdos/README.md) for
the complete build and run instructions.

Standalone OpenTOPAS images (for testing simulations without the webserver)
are documented in [docker/opentopas/README.md](docker/opentopas/README.md).

## Project layout

```
pregdos/          Python package (Flask webserver, DICOM conversion)
tests/            pytest test suite
docker/
    opentopas/    Standalone supported OpenTOPAS images (v4.3.0, v4.2.3)
    slurm/        Standalone SLURM image (for testing)
    pregdos/      Combined production image
```

## Roadmap / TODO

See [TODO.md](TODO.md) for the full list of open tasks.

## Acknowledgements

This work is part of the
[SONORA project](https://pianoforte-partnership.eu/sonora/), which has received
funding from the European Union's EURATOM research and innovation programme
under grant agreement No 101061037
([PIANOFORTE](https://pianoforte-partnership.eu/) - European Partnership for
Radiation Protection Research).
