# OpenTOPAS Docker Images

Standalone development/test image with Geant4 + OpenTOPAS compiled from source.

PregDos requires OpenTOPAS 4.2.3 or newer. Older TOPAS/OpenTOPAS builds are
unsupported because they can corrupt multithreaded scorer statistics (issue #49).
4.3.0 is the recommended version.

| Dockerfile | OpenTOPAS | Geant4 | Qt |
| --- | --- | --- | --- |
| `docker/opentopas/4.3.0/Dockerfile` | v4.3.0 | 11.4.2 | Qt6 |
| `docker/opentopas/4.2.3/Dockerfile` | v4.2.3 | 11.3.2 | Qt6 |

Each Dockerfile follows the `OpenTOPAS_quickStart_Debian.md` of its OpenTOPAS version:
the same packages, build options and Geant4 datasets. The 4.3.0 image has every dataset
that guide lists, LEND (about 8 GB unpacked) included.

## Build

```bash
docker build -t pregdos-base-opentopas-v4.3.0 -f docker/opentopas/4.3.0/Dockerfile .
```

Override versions:

```bash
docker build -t pregdos-base-opentopas-v4.3.0 -f docker/opentopas/4.3.0/Dockerfile . \
    --build-arg GEANT4_VERSION=11.4.2 \
    --build-arg OPENTOPAS_REF=v4.3.0
```

> **Note:** Geant4 takes substantial time to compile. The dataset download adds
> another ~5-10 minutes, more for 4.3.0 with LEND. Subsequent builds use the Docker
> layer cache unless `GEANT4_VERSION` changes.

## Run

```bash
docker run -it --rm pregdos-base-opentopas-v4.3.0
```

## Verify TOPAS works

```bash
docker run --rm pregdos-base-opentopas-v4.3.0 /opt/TOPAS/OpenTOPAS-install/bin/topas --version
```

## Notes

- Base image: `debian:trixie` (both)
- SLURM is **not** included here — use `docker/pregdos/` for the full
  production image (OpenTOPAS + SLURM + webserver).
- `OPENTOPAS_REF` accepts any supported OpenTOPAS git branch, tag, or commit hash.
  PregDos requires the resulting TOPAS runtime to be OpenTOPAS 4.2.3 or newer.
- `GEANT4_VERSION` must match a tag on the
  [Geant4 GitLab](https://gitlab.cern.ch/geant4/geant4/-/tags) and a
  corresponding `lib/Geant4-<version>` directory produced by the build. The Geant4
  datasets are fixed per Dockerfile, so changing `GEANT4_VERSION` alone gives a
  mismatched data set.
- Qt6 is required for OpenTOPAS v4.2.3 and v4.3.0.
- Known working combinations:
  - `GEANT4_VERSION=11.4.2` + `OPENTOPAS_REF=v4.3.0` (Qt6)
  - `GEANT4_VERSION=11.3.2` + `OPENTOPAS_REF=v4.2.3` (Qt6)
