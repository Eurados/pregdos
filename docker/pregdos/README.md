# PregDos — Combined Production Image

Single Docker container running the full PregDos pipeline:
- **OpenTOPAS** (Geant4 + TOPAS Monte Carlo simulation)
- **SLURM** (job scheduling, compiled without systemd)
- **PregDos webserver** (Flask application served by Gunicorn)

The pregdos image does **not** recompile Geant4 or OpenTOPAS — it reuses a
pre-built OpenTOPAS image. Build that first, then build this one.

## Step 1 — Build the OpenTOPAS base image

```bash
docker build -t pregdos-base-opentopas-v4.3.0 -f docker/opentopas/4.3.0/Dockerfile .
```

This takes ~35 minutes (Geant4 compile + dataset download). Subsequent builds
use the Docker layer cache unless `GEANT4_VERSION` changes.

PregDos requires OpenTOPAS 4.2.3 or newer; 4.3.0 is recommended, and is what the
pregdos build uses by default. Older TOPAS/OpenTOPAS builds are unsupported because they
can corrupt multithreaded scorer statistics (issue #49).

## Step 2 — Build the combined pregdos image

```bash
docker build -t pregdos -f docker/pregdos/Dockerfile .
```

Override the SLURM version or pregdos package version:

```bash
docker build -t pregdos -f docker/pregdos/Dockerfile . \
    --build-arg SLURM_VERSION=25.11.4 \
    --build-arg PREGDOS_VERSION=1.0.0
```

To point the pregdos build at a custom supported OpenTOPAS base image:

```bash
docker build -t pregdos -f docker/pregdos/Dockerfile . \
    --build-arg OPENTOPAS_IMAGE=pregdos-base-opentopas-v4.2.3   # e.g. to stay on 4.2.3
```

## Run

```bash
docker run --rm -it --hostname localhost -p 5000:5000 pregdos
```

Job working directories and SLURM logs are under `/home/slurm/jobs/`.

Without further setup, conversions use the examples shipped with dicomexport (DCPT's beam
models, other centres' range shifters). To use a site's own data, mount its dicomexport
configuration directory and name it:

```bash
docker run --rm -it --hostname localhost -p 5000:5000 \
    -v /path/to/dicomexport_config:/etc/dicomexport:ro \
    -e PREGDOS_DICOMEXPORT_CONFIG_DIR=/etc/dicomexport \
    pregdos
```

`docs/installation.md` ("The site's dicomexport data") shows how to create that directory.

To debug interactively:

```bash
docker exec -it $(docker ps -q --filter ancestor=pregdos) /bin/bash
```

The webserver starts automatically and is available at http://localhost:5000. Gunicorn runs
in the foreground with one worker and eight threads; flags after the image name go to
`pregdos-web`, for example `--workers 2`. Use `docker stop --time 130` to allow the
120-second graceful shutdown period for in-flight requests.

## Submit jobs

Jobs must be submitted as the `slurm` user:

```bash
su - slurm
sbatch --wrap="topas my_simulation.txt"
squeue
```

## TODO

See [TODO.md](../../TODO.md) at the project root for the full list.
