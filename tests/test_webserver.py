import contextlib
import csv
import io
import hashlib
import json
import os
import zipfile
from pathlib import Path
from unittest.mock import MagicMock
import pydicom
import pytest

from pregdos import (dicom_intake, executor, overrides, reporting, results, rtdose,
                     structure_metrics, studies, webserver)
from tests import dicom_factory
from pregdos.webserver import app
from pregdos.models import ConversionParameters, ConversionResult


class FakeSbatchResult:
    returncode = 0
    stdout = "Submitted batch job 42\n"
    stderr = ""


@pytest.fixture
def client(tmp_path):
    app.config["TESTING"] = True
    app.config["WORK_DIR"] = str(tmp_path)
    with app.test_client() as c:
        yield c


@pytest.fixture(autouse=True)
def _allow_submit(monkeypatch):
    """Let /submit through by default; the #49 toolchain guard has its own test.  Otherwise
    every submit test would depend on the host's installed TOPAS version."""
    monkeypatch.setattr("pregdos.webserver.versions.submit_blocker", lambda: None)


# The smallest table the upload accepts (#131): Schneider, two sections, a correction vector as
# long as they span, and MinImagingValue left at TOPAS's -1000, where the sections start.
VALID_TABLE = b"""\
s:Ge/Patient/ImagingToMaterialConverter = "Schneider"
iv:Ge/Patient/SchneiderHounsfieldUnitSections = 2 -1000 -998
uv:Ge/Patient/SchneiderDensityOffset = 1 1.0
uv:Ge/Patient/SchneiderDensityFactor = 1 0.0
uv:Ge/Patient/SchneiderDensityFactorOffset = 1 0.0
uv:Ge/Patient/DensityCorrection = 2 1.0 1.0
"""


def _make_study(tmp_path, name="mystudy"):
    """Create a study on disk as /upload would leave it."""
    _, path = studies.create_study(tmp_path, name)
    (path / "beam.csv").write_text("col1,col2")
    (path / "material.txt").write_text("hu,material")
    return path


# --- GET / ---

def test_upload_page_loads(client):
    response = client.get("/")
    assert response.status_code == 200
    assert b"form" in response.data.lower()
    assert b'href="/favicon.ico"' in response.data


# --- beam models and tables from the dicomexport config dir (#128) ---

def _site_config(root, beam_models=("A.csv", "B.csv"), tables=("HUtoMaterialSite.txt",)):
    """A site's dicomexport configuration directory, as --init-config and an admin leave it."""
    for sub, names in (("beam_models", beam_models), ("ct_to_material", tables)):
        (root / sub).mkdir(parents=True)
        for name in names:
            if sub == "ct_to_material":
                (root / sub / name).write_bytes(VALID_TABLE)        # checked at upload (#131)
            else:
                (root / sub / name).write_text(f"contents of {name}")
    return root


def _select(body: str, name: str) -> str:
    start = body.index(f'name="{name}"')
    return body[start:body.index("</select>", start)]


def test_upload_page_offers_dicomexport_s_examples_and_says_so(client):
    """No site directory: the shipped examples, the default preselected, and a warning."""
    body = client.get("/upload").data.decode()

    beam_models = _select(body, "beam_model_source")
    assert '<option value="DCPT_beam_model__v5.csv" selected>' in beam_models
    assert '<option value="DCPT_beam_model__v2.csv">' in beam_models
    assert '<option value="HUtoMaterialSchneider.txt" selected>' in _select(body, "material_table_source")
    assert "examples shipped with dicomexport" in body


def test_a_site_directory_without_a_default_makes_the_user_choose(client, tmp_path, monkeypatch):
    """Two beam models and no default: PregDos never picks a calibration on the site's behalf."""
    monkeypatch.setenv("PREGDOS_DICOMEXPORT_CONFIG_DIR", str(_site_config(tmp_path / "site")))

    body = client.get("/upload").data.decode()

    beam_models = _select(body, "beam_model_source")
    assert '<option value="" selected>Choose' in beam_models
    assert '<option value="A.csv">' in beam_models and '<option value="B.csv">' in beam_models
    # A single table is dicomexport's default, so it is preselected.
    assert '<option value="HUtoMaterialSite.txt" selected>' in _select(body, "material_table_source")
    assert "examples shipped with dicomexport" not in body


def test_a_missing_site_directory_leaves_upload_as_the_only_choice(client, tmp_path, monkeypatch):
    monkeypatch.setenv("PREGDOS_DICOMEXPORT_CONFIG_DIR", str(tmp_path / "absent"))

    body = client.get("/upload").data.decode()

    assert "does not exist" in body
    assert '<option value="upload" selected>' in _select(body, "beam_model_source")


def test_upload_copies_the_chosen_files_from_the_site_directory(client, tmp_path, monkeypatch):
    """The study holds what it was converted with, even after the site's directory changes."""
    site = _site_config(tmp_path / "site")
    monkeypatch.setenv("PREGDOS_DICOMEXPORT_CONFIG_DIR", str(site))
    source = tmp_path / "src"
    dicom_factory.flat_study(source)

    resp = client.post("/upload", data={
        "beam_model_source": "B.csv", "material_table_source": "HUtoMaterialSite.txt",
        "study_dir": _dir_upload(source),
    }, content_type="multipart/form-data", follow_redirects=True)

    assert b"CTV" in resp.data                              # the setup page rendered
    study = studies.study_path(tmp_path, "study")
    assert (study / "B.csv").read_text() == "contents of B.csv"
    assert (study / "HUtoMaterialSite.txt").read_bytes() == VALID_TABLE


@pytest.mark.parametrize("name", ["C.csv", "../../etc/passwd", "/etc/passwd"])
def test_upload_refuses_a_file_the_site_directory_does_not_list(client, tmp_path, monkeypatch, name):
    """The form names a file; the path always comes from dicomexport's listing."""
    monkeypatch.setenv("PREGDOS_DICOMEXPORT_CONFIG_DIR", str(_site_config(tmp_path / "site")))
    source = tmp_path / "src"
    dicom_factory.flat_study(source)

    resp = client.post("/upload", data={
        "beam_model_source": name, "material_table_source": "HUtoMaterialSite.txt",
        "study_dir": _dir_upload(source),
    }, content_type="multipart/form-data", follow_redirects=True)

    assert b"is not in the dicomexport configuration directory" in resp.data
    assert studies.list_studies(tmp_path) == []


BAD_TABLE = VALID_TABLE.replace(b"Sections = 2 -1000 -998", b"Sections = 2 -1024 -1022")


def test_an_uploaded_table_topas_would_read_out_of_bounds_is_refused(client, tmp_path):
    """#131: checked as it is uploaded, before anything is created, with the fix named."""
    source = tmp_path / "src"
    dicom_factory.flat_study(source)
    data = _upload_data(source)
    data["material_table"] = (io.BytesIO(BAD_TABLE), "SPRtoMaterial.txt")

    body = client.post("/upload", data=data, content_type="multipart/form-data",
                       follow_redirects=True).data.decode()

    assert "CT-number-to-material table SPRtoMaterial.txt cannot be used" in body
    assert "set i:Ge/Patient/MinImagingValue = -1024" in body
    assert studies.list_studies(tmp_path) == []


def test_a_site_table_topas_would_read_out_of_bounds_is_refused(client, tmp_path, monkeypatch):
    """The site's directory is no exception: a table there is checked when it is chosen."""
    site = _site_config(tmp_path / "site")
    (site / "ct_to_material" / "HUtoMaterialSite.txt").write_bytes(BAD_TABLE)
    monkeypatch.setenv("PREGDOS_DICOMEXPORT_CONFIG_DIR", str(site))
    source = tmp_path / "src"
    dicom_factory.flat_study(source)

    body = client.post("/upload", data={
        "beam_model_source": "A.csv", "material_table_source": "HUtoMaterialSite.txt",
        "study_dir": _dir_upload(source),
    }, content_type="multipart/form-data", follow_redirects=True).data.decode()

    assert "HUtoMaterialSite.txt cannot be used" in body
    assert studies.list_studies(tmp_path) == []


def test_upload_without_a_chosen_beam_model_says_so(client):
    resp = client.post("/upload", data={"beam_model_source": ""}, follow_redirects=True)
    assert b"Choose a beam model." in resp.data


def test_favicon_loads(client):
    response = client.get("/favicon.ico")
    assert response.status_code == 200
    assert response.mimetype == "image/svg+xml"
    assert response.data.startswith(b"<svg")


# --- POST /upload validation ---

def test_upload_missing_beam_model(client):
    response = client.post("/upload", data={}, follow_redirects=True)
    assert response.status_code == 200
    assert b"Beam model required" in response.data


def test_upload_missing_study(client):
    data = {
        "beam_model": (io.BytesIO(b"col1,col2"), "beam.csv"),
        "material_table": (io.BytesIO(VALID_TABLE), "material.txt"),
    }
    response = client.post("/upload", data=data, content_type="multipart/form-data", follow_redirects=True)
    assert response.status_code == 200
    assert b"Provide either a ZIP or a folder" in response.data


def test_upload_both_zip_and_folder_rejected(client):
    data = {
        "beam_model": (io.BytesIO(b"col1,col2"), "beam.csv"),
        "material_table": (io.BytesIO(VALID_TABLE), "material.txt"),
        "study_zip": (io.BytesIO(b"PK\x03\x04"), "study.zip"),
        "study_dir": (io.BytesIO(b"data"), "study/file.dcm"),
    }
    response = client.post("/upload", data=data, content_type="multipart/form-data", follow_redirects=True)
    assert response.status_code == 200
    assert b"either ZIP or Folder" in response.data


def test_upload_of_non_dicom_leaves_no_study_behind(client, tmp_path):
    """A failed upload must not leave a half-populated study directory."""
    data = {
        "beam_model": (io.BytesIO(b"col1,col2"), "beam.csv"),
        "material_table": (io.BytesIO(VALID_TABLE), "material.txt"),
        "study_dir": (io.BytesIO(b"data"), "study/CT.1.dcm"),
    }
    response = client.post("/upload", data=data, content_type="multipart/form-data", follow_redirects=True)
    assert response.status_code == 200
    assert b"No DICOM files found in the upload" in response.data
    assert studies.list_studies(tmp_path) == []


# --- DICOM intake through the upload route (issue #52) ---

def _dir_upload(source_root, prefix="study"):
    """Build the multipart `study_dir` payload a browser folder-upload produces."""
    files = []
    for p in sorted(source_root.rglob("*")):
        if p.is_file():
            rel = p.relative_to(source_root)
            files.append((io.BytesIO(p.read_bytes()), f"{prefix}/{rel.as_posix()}"))
    return files


def _upload_data(source_root, prefix="study"):
    return {
        "beam_model": (io.BytesIO(b"col1,col2"), "beam.csv"),
        "material_table": (io.BytesIO(VALID_TABLE), "material.txt"),
        "study_dir": _dir_upload(source_root, prefix),
    }


def test_upload_flattens_a_nested_ct(client, tmp_path):
    """The #52 failure: CT in a `CT/` subdirectory, RTDOSE at the top.  TOPAS scans
    DicomDirectory non-recursively, so everything must end up side by side."""
    source = tmp_path / "src"
    dicom_factory.brain_layout(source)

    resp = client.post("/upload", data=_upload_data(source, "Brain"),
                       content_type="multipart/form-data", follow_redirects=True)
    assert resp.status_code == 200
    assert b"CTV" in resp.data and b"Fetus" in resp.data      # the setup page rendered

    dicom = studies.dicom_path(tmp_path, "Brain")
    assert [p.name for p in dicom.iterdir() if p.is_dir()] == []   # no subdirectories left
    modalities = dicom_intake.scan(dicom).modalities
    assert modalities == {"CT": 3, "RTSTRUCT": 1, "RTPLAN": 1, "RTDOSE": 1}


def test_upload_accepts_an_already_flat_study(client, tmp_path):
    source = tmp_path / "src"
    dicom_factory.flat_study(source)
    resp = client.post("/upload", data=_upload_data(source),
                       content_type="multipart/form-data", follow_redirects=True)
    assert b"CTV" in resp.data
    assert dicom_intake.scan(studies.dicom_path(tmp_path, "study")).modalities["CT"] == 3


@pytest.mark.parametrize("modality", ["RTSTRUCT", "RTPLAN", "RTDOSE"])
def test_upload_rejects_a_study_missing_a_modality(client, tmp_path, modality):
    source = tmp_path / "src"
    dicom_factory.flat_study(source)
    for f in dicom_intake.scan(source).by_modality(modality):
        f.path.unlink()

    resp = client.post("/upload", data=_upload_data(source),
                       content_type="multipart/form-data", follow_redirects=True)
    assert f"No {modality} files found".encode() in resp.data
    assert studies.list_studies(tmp_path) == []      # nothing left behind


def test_upload_rejects_two_ct_series(client, tmp_path):
    """Flattening would merge them into one impossible patient."""
    source = tmp_path / "src"
    dicom_factory.flat_study(source)
    dicom_factory.write(source / "other" / "CT.x.dcm", "CT", series="1.2.826.0.1.1.99")

    resp = client.post("/upload", data=_upload_data(source),
                       content_type="multipart/form-data", follow_redirects=True)
    assert b"2 CT series" in resp.data
    assert studies.list_studies(tmp_path) == []


def test_upload_rejects_two_patients(client, tmp_path):
    source = tmp_path / "src"
    dicom_factory.flat_study(source)
    dicom_factory.write(source / "CT.other.dcm", "CT", patient="PAT2")

    resp = client.post("/upload", data=_upload_data(source),
                       content_type="multipart/form-data", follow_redirects=True)
    assert b"more than one patient" in resp.data
    assert studies.list_studies(tmp_path) == []


def test_upload_warns_about_multiple_rtdose_but_proceeds(client, tmp_path):
    """The Brain study has three per-field RTDOSE files; only the optional in-field scorer
    cares which grid is cloned."""
    source = tmp_path / "src"
    dicom_factory.flat_study(source)
    dicom_factory.write(source / "RD.2.dcm", "RTDOSE")
    dicom_factory.write(source / "RD.3.dcm", "RTDOSE")

    resp = client.post("/upload", data=_upload_data(source),
                       content_type="multipart/form-data", follow_redirects=True)
    assert b"Found 3 RTDOSE files" in resp.data
    assert b"CTV" in resp.data                        # warned, but the setup page rendered


def test_upload_discards_unusable_files(client, tmp_path):
    """`dicom/` is the directory TOPAS scans; nothing else belongs in it."""
    source = tmp_path / "src"
    dicom_factory.flat_study(source)
    (source / "DICOMDIR").write_text("junk")

    resp = client.post("/upload", data=_upload_data(source),
                       content_type="multipart/form-data", follow_redirects=True)
    assert b"Discarded 1 unusable file" in resp.data
    assert not (studies.dicom_path(tmp_path, "study") / "DICOMDIR").exists()


# --- Download path traversal ---

def test_download_nonexistent_file_redirects(client):
    response = client.get("/download/somestudy/run_20260101_000000/topas_field01.txt", follow_redirects=True)
    assert response.status_code == 200
    assert b"form" in response.data.lower()


def test_download_rejects_bad_run_id(client):
    response = client.get("/download/somestudy/../../etc/passwd", follow_redirects=True)
    # Flask's router will not match a run_id containing slashes at all.
    assert response.status_code in (200, 404)


def test_download_traversal_stripped_by_secure_filename(client):
    from werkzeug.utils import secure_filename
    assert secure_filename("../../etc/passwd") == "etc_passwd"
    assert secure_filename("..") == ""


# --- extract_zip path traversal ---

def test_extract_zip_rejects_traversal(tmp_path):
    from pregdos.webserver import extract_zip

    source_dir = tmp_path / "source"
    source_dir.mkdir()
    dest_dir = tmp_path / "study" / "dicom"

    zip_path = source_dir / "evil.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("../outside.txt", "malicious content")

    class FakeUpload:
        filename = "evil.zip"

        def save(self, path):
            import shutil
            shutil.copy(zip_path, path)

    with pytest.raises(Exception, match="Unsafe zip entry"):
        extract_zip(FakeUpload(), str(dest_dir))


def test_extract_zip_leaves_no_archive_behind(tmp_path):
    from pregdos.webserver import extract_zip

    zip_path = tmp_path / "study.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("CT.1.dcm", "pixels")

    class FakeUpload:
        filename = "study.zip"

        def save(self, path):
            import shutil
            shutil.copy(zip_path, path)

    dest = tmp_path / "study" / "dicom"
    extract_zip(FakeUpload(), str(dest))
    assert (dest / "CT.1.dcm").read_text() == "pixels"
    # the scratch copy of the archive is removed
    assert list(dest.parent.glob("*.part")) == []


# --- /submit route ---

def test_submit_rejects_unknown_run(client, tmp_path):
    _make_study(tmp_path)
    response = client.post(
        "/submit",
        data={"study_name": "mystudy", "run_id": "run_20260101_000000", "out_files": "topas_field01.txt"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Run directory not found" in response.data


def test_submit_rejects_bad_run_id(client, tmp_path):
    _make_study(tmp_path)
    response = client.post(
        "/submit",
        data={"study_name": "mystudy", "run_id": "../../etc", "out_files": "x.txt"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Invalid study path" in response.data


def test_submit_missing_file_flashes_error(client, tmp_path):
    _make_study(tmp_path)
    run_id, _ = studies.create_run(tmp_path, "mystudy")
    response = client.post(
        "/submit",
        data={"study_name": "mystudy", "run_id": run_id, "out_files": "topas_field01.txt"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"not found" in response.data


def test_submit_runs_topas_in_the_run_dir_without_copying(client, tmp_path, mocker, monkeypatch):
    """sbatch must --chdir into the run dir: the .txt's relative DicomDirectory only
    resolves from there, and the file is never moved (#41)."""
    monkeypatch.setenv("PREGDOS_EXECUTOR", "slurm")
    _make_study(tmp_path)
    run_id, run_dir = studies.create_run(tmp_path, "mystudy")
    (run_dir / "topas_field01.txt").write_text("# topas input")

    mock_run = mocker.patch("pregdos.executor.subprocess.run", return_value=FakeSbatchResult())
    mocker.patch("pregdos.executor.os.geteuid", return_value=1000)
    response = client.post(
        "/submit",
        data={"study_name": "mystudy", "run_id": run_id, "out_files": "topas_field01.txt"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"42" in response.data

    cmd = mock_run.call_args[0][0]
    assert "sbatch" in cmd
    assert f"--chdir={run_dir}" in cmd
    # the generated file stays where it was generated
    assert (run_dir / "topas_field01.txt").is_file()


def test_submit_runs_structure_mask_prepass_before_fields(client, tmp_path, mocker, monkeypatch):
    monkeypatch.setenv("PREGDOS_EXECUTOR", "slurm")
    _make_study(tmp_path)
    run_id, run_dir = studies.create_run(tmp_path, "mystudy")
    (run_dir / "structure_mask_prepass.txt").write_text("# mask prepass")
    (run_dir / "topas_field01.txt").write_text("# topas input")

    # The partition list is not what this test is about (#146); sinfo would be the first call.
    mocker.patch("pregdos.webserver.partitions.list_partitions", return_value=None)
    mock_run = mocker.patch("pregdos.executor.subprocess.run", return_value=FakeSbatchResult())
    mocker.patch("pregdos.executor.os.geteuid", return_value=1000)
    response = client.post(
        "/submit",
        data={"study_name": "mystudy", "run_id": run_id, "out_files": "topas_field01.txt"},
        follow_redirects=True,
    )
    assert response.status_code == 200

    submitted = [call.args[0][-1] for call in mock_run.call_args_list]
    assert "structure_mask_prepass.txt" in submitted[0]
    assert "topas_field01.txt" in submitted[1]


def test_submit_without_slurm_runs_locally(client, tmp_path, monkeypatch):
    """The regression that motivated #43: a workstation has TOPAS but no sbatch/runuser,
    and /submit used to crash with FileNotFoundError: 'runuser'."""
    monkeypatch.delenv("PREGDOS_EXECUTOR", raising=False)
    monkeypatch.setattr("pregdos.executor.shutil.which", lambda name: None)  # no sbatch
    monkeypatch.setenv("TOPAS_BIN", "true")

    _make_study(tmp_path)
    run_id, run_dir = studies.create_run(tmp_path, "mystudy")
    (run_dir / "topas_field01.txt").write_text("# topas input")

    response = client.post(
        "/submit",
        data={"study_name": "mystudy", "run_id": run_id, "out_files": "topas_field01.txt"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"locally in the background" in response.data
    assert (run_dir / "run.json").is_file()


def test_submit_refused_on_broken_toolchain(client, tmp_path, monkeypatch):
    """#49 pre-flight guard: an unsupported OpenTOPAS (or missing G4 data) must stop the
    submission before any hours-long field is launched."""
    monkeypatch.setattr("pregdos.webserver.versions.submit_blocker",
                        lambda: "OpenTOPAS 4.1.p0 corrupts the scorer Sum (issue #49).")
    _make_study(tmp_path)
    run_id, run_dir = studies.create_run(tmp_path, "mystudy")
    (run_dir / "topas_field01.txt").write_text("# topas input")

    resp = client.post(
        "/submit",
        data={"study_name": "mystudy", "run_id": run_id, "out_files": "topas_field01.txt"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"Cannot submit" in resp.data and b"#49" in resp.data
    assert not (run_dir / "run.json").exists()      # nothing was launched


def test_debug_env_cannot_enable_an_interactive_debugger(monkeypatch, mocker, capsys):
    monkeypatch.setenv("PREGDOS_DEBUG", "1")
    run = mocker.patch("pregdos.server.serve")
    webserver.main([])
    assert "PREGDOS_DEBUG is ignored" in capsys.readouterr().err
    assert "debug" not in run.call_args.kwargs


# ---------------------------------------------------------------------------
# Where the server listens: [server] host/port/TLS, and the flags that beat them
# ---------------------------------------------------------------------------

def test_listen_address_defaults_to_all_interfaces_on_5000(mocker):
    """The historical hard-coded values are still the defaults -- the container relies on them."""
    from pregdos import webserver
    run = mocker.patch("pregdos.server.serve")
    webserver.main([])
    assert run.call_args.kwargs["host"] == "0.0.0.0"
    assert run.call_args.kwargs["port"] == 5000
    assert run.call_args.kwargs["certfile"] is None
    assert run.call_args.kwargs["keyfile"] is None


def test_config_file_moves_the_listen_address(write_config, mocker):
    from pregdos import webserver
    write_config('[server]\nhost = "127.0.0.1"\nport = 8080\n')
    run = mocker.patch("pregdos.server.serve")
    webserver.main([])
    assert run.call_args.kwargs["host"] == "127.0.0.1"
    assert run.call_args.kwargs["port"] == 8080


def test_flags_beat_the_config_file(write_config, mocker):
    from pregdos import webserver
    write_config('[server]\nhost = "127.0.0.1"\nport = 8080\n')
    run = mocker.patch("pregdos.server.serve")
    webserver.main(["--host", "10.0.0.1", "--port", "9999"])
    assert run.call_args.kwargs["host"] == "10.0.0.1"
    assert run.call_args.kwargs["port"] == 9999


def test_port_zero_stays_expressible_on_the_command_line(mocker):
    """0 means "bind an ephemeral port", so the override cannot be a truthiness test."""
    from pregdos import webserver
    run = mocker.patch("pregdos.server.serve")
    webserver.main(["--port", "0"])
    assert run.call_args.kwargs["port"] == 0


def test_out_of_range_port_flag_is_rejected_before_binding(mocker):
    from pregdos import webserver
    run = mocker.patch("pregdos.server.serve")
    with pytest.raises(SystemExit) as exc:
        webserver.main(["--port", "70000"])
    assert exc.value.code == 2
    run.assert_not_called()


def test_tls_pair_is_passed_to_the_server(tmp_path, write_config, mocker):
    from pregdos import webserver
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert.write_text("-----BEGIN CERTIFICATE-----\n")
    key.write_text("-----BEGIN PRIVATE KEY-----\n")
    write_config(f'[server]\nssl_cert = "{cert}"\nssl_key = "{key}"\n')
    context = mocker.patch("pregdos.webserver.ssl.SSLContext")
    run = mocker.patch("pregdos.server.serve")
    webserver.main([])
    context.return_value.load_cert_chain.assert_called_once_with(str(cert), str(key))
    assert run.call_args.kwargs["certfile"] == str(cert)
    assert run.call_args.kwargs["keyfile"] == str(key)


def test_invalid_certificate_is_rejected_before_binding(tmp_path, write_config, mocker, capsys):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert.write_text("not a certificate")
    key.write_text("not a key")
    write_config(f'[server]\nssl_cert = "{cert}"\nssl_key = "{key}"\n')
    run = mocker.patch("pregdos.server.serve")
    with pytest.raises(SystemExit) as exc:
        webserver.main([])
    assert exc.value.code == 2
    assert "could not load TLS certificate/key" in capsys.readouterr().err
    run.assert_not_called()


def test_missing_certificate_file_is_named_before_binding(tmp_path, write_config, mocker):
    """A path typo must not surface as a Werkzeug traceback on the first HTTPS request."""
    from pregdos import webserver
    key = tmp_path / "key.pem"
    key.write_text("-----BEGIN PRIVATE KEY-----\n")
    write_config(f'[server]\nssl_cert = "{tmp_path / "absent.pem"}"\nssl_key = "{key}"\n')
    run = mocker.patch("pregdos.server.serve")
    with pytest.raises(SystemExit) as exc:
        webserver.main([])
    assert exc.value.code == 2
    run.assert_not_called()


# ---------------------------------------------------------------------------
# The run directory must belong to whoever sbatch will run as
# ---------------------------------------------------------------------------

def test_run_dir_is_handed_to_the_configured_submit_user(tmp_path, write_config, mocker):
    """A site submitting as its own account must not have the directory given to `slurm`."""
    from pregdos import executor, webserver
    write_config('[scheduler]\nsubmit_as_user = "pregdos"\n')
    mocker.patch.object(executor, "select_backend", return_value=executor.SLURM)
    mocker.patch.object(executor, "submit_run",
                        return_value=executor.RunInfo(backend=executor.SLURM, submitted="now"))
    chown = mocker.patch.object(webserver.shutil, "chown")
    run_dir = tmp_path / "run_x"
    run_dir.mkdir()
    (run_dir / "topas_field01.txt").write_text("# topas")

    with webserver.app.test_request_context():
        webserver._submit_topas_files("study", "run_x", run_dir, ["topas_field01.txt"])

    chown.assert_called_once_with(run_dir, user="pregdos", group="pregdos")


def test_run_dir_is_left_alone_when_pregdos_submits_as_itself(tmp_path, write_config, mocker):
    """submit_as_user = "" means no privilege drop, so the ownership is already correct."""
    from pregdos import executor, webserver
    write_config('[scheduler]\nsubmit_as_user = ""\n')
    mocker.patch.object(executor, "select_backend", return_value=executor.SLURM)
    mocker.patch.object(executor, "submit_run",
                        return_value=executor.RunInfo(backend=executor.SLURM, submitted="now"))
    chown = mocker.patch.object(webserver.shutil, "chown")
    run_dir = tmp_path / "run_x"
    run_dir.mkdir()
    (run_dir / "topas_field01.txt").write_text("# topas")

    with webserver.app.test_request_context():
        webserver._submit_topas_files("study", "run_x", run_dir, ["topas_field01.txt"])

    chown.assert_not_called()


def test_secret_key_is_not_insecure_example_value():
    assert app.secret_key
    assert app.secret_key != "pregdos_secret_key"


# ---------------------------------------------------------------------------
# The persistent session signing key
#
# A key that changes per process invalidates every signed cookie on restart, which today
# loses flash messages and -- once there is a login -- signs everybody out.  It must also be
# the same key in every worker under a multi-process WSGI server.
# ---------------------------------------------------------------------------

@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    """Point the key at a tmp state directory, the way systemd's StateDirectory= does."""
    path = tmp_path / "state"
    path.mkdir()
    monkeypatch.setenv("STATE_DIRECTORY", str(path))
    monkeypatch.delenv("PREGDOS_SECRET_KEY", raising=False)
    original = app.secret_key
    yield path
    app.secret_key = original


def test_secret_key_path_follows_systemd_state_directory(state_dir):
    assert webserver._secret_key_path() == state_dir / "secret_key"


def test_secret_key_path_takes_the_first_of_a_colon_separated_list(tmp_path, monkeypatch):
    """systemd may hand over several directories; the first is the one it made for us."""
    monkeypatch.setenv("STATE_DIRECTORY", f"{tmp_path}/a:{tmp_path}/b")
    assert webserver._secret_key_path() == tmp_path / "a" / "secret_key"


def test_secret_key_path_falls_back_to_xdg_state_home(tmp_path, monkeypatch):
    monkeypatch.delenv("STATE_DIRECTORY", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert webserver._secret_key_path() == tmp_path / "pregdos" / "secret_key"


def test_ensure_secret_key_creates_the_file_0600_and_uses_it(state_dir):
    note = webserver.ensure_secret_key()

    key_file = state_dir / "secret_key"
    assert key_file.stat().st_mode & 0o777 == 0o600
    assert app.secret_key == key_file.read_text().strip()
    assert app.secret_key
    assert "created" in note


def test_ensure_secret_key_reuses_an_existing_key(state_dir):
    (state_dir / "secret_key").write_text("already-here\n")
    (state_dir / "secret_key").chmod(0o600)

    note = webserver.ensure_secret_key()

    assert app.secret_key == "already-here"
    assert "read from" in note


def test_ensure_secret_key_does_not_clobber_a_key_written_concurrently(state_dir, mocker):
    """O_EXCL is the claim: the worker that loses the race reads the winner's key.

    Two workers each writing their own key would reject each other's cookies, which under a
    multi-process WSGI server looks like a login that randomly forgets itself.
    """
    real_open = webserver.os.open

    def winner_gets_there_first(path, flags, mode=0o777):
        Path(path).write_text("written-by-the-other-worker\n")
        Path(path).chmod(0o600)
        return real_open(path, flags, mode)      # now raises FileExistsError

    mocker.patch.object(webserver.os, "open", side_effect=winner_gets_there_first)

    webserver.ensure_secret_key()

    assert app.secret_key == "written-by-the-other-worker"


def test_ensure_secret_key_refuses_a_key_other_accounts_can_read(state_dir):
    (state_dir / "secret_key").write_text("leaked\n")
    (state_dir / "secret_key").chmod(0o644)

    with pytest.raises(RuntimeError, match="forge a signed session"):
        webserver.ensure_secret_key()


def test_ensure_secret_key_refuses_an_empty_key_file(state_dir):
    (state_dir / "secret_key").write_text("")
    (state_dir / "secret_key").chmod(0o600)

    with pytest.raises(RuntimeError, match="empty"):
        webserver.ensure_secret_key()


def test_environment_secret_key_wins_and_writes_nothing(state_dir, monkeypatch):
    """The container has no state directory to keep, so the env var must still be enough."""
    monkeypatch.setenv("PREGDOS_SECRET_KEY", "from-the-environment")

    note = webserver.ensure_secret_key()

    assert not (state_dir / "secret_key").exists()
    assert "PREGDOS_SECRET_KEY" in note
    # The message is not the point: this function's job is to leave the app holding the key
    # it reports, and reporting one it never assigned lets the two paths diverge unnoticed.
    assert app.secret_key == "from-the-environment"


def test_stored_secret_key_ignores_a_world_readable_file(state_dir):
    """Import time cannot report, so it falls back to a per-process key -- which fails closed."""
    (state_dir / "secret_key").write_text("leaked\n")
    (state_dir / "secret_key").chmod(0o644)

    assert webserver._stored_secret_key() == ""


def test_stored_secret_key_is_empty_when_there_is_no_file(state_dir):
    assert webserver._stored_secret_key() == ""


def test_ensure_secret_key_waits_for_the_winner_to_finish_writing(state_dir, mocker):
    """O_EXCL makes the path *exist* before its contents are there.

    The loser used to catch FileExistsError and read immediately, so on a concurrent fresh
    deployment -- two `pregdos.wsgi` imports at once, which is what that module is for -- it
    could read an empty file and abort startup on a key it merely arrived too early for.
    Holding the lock across the whole create-or-read closes that window.
    """
    key_path = state_dir / "secret_key"
    key_path.write_text("")                  # claimed with O_EXCL, not yet written into
    key_path.chmod(0o600)

    @contextlib.contextmanager
    def the_winner_finishes_while_we_wait(path):
        path.write_text("written-by-the-worker-that-got-there-first\n")
        path.chmod(0o600)
        yield

    mocker.patch.object(webserver.portable, "lock_file",
                        side_effect=the_winner_finishes_while_we_wait)

    webserver.ensure_secret_key()

    assert app.secret_key == "written-by-the-worker-that-got-there-first"


def test_ensure_secret_key_reports_a_key_file_that_is_not_utf8(state_dir):
    """UnicodeDecodeError is a ValueError, so main() -- which converts OSError and RuntimeError
    -- would have shown a traceback instead of the path-specific error this promises."""
    (state_dir / "secret_key").write_bytes(b"\xff\xfe not text \x00\n")
    (state_dir / "secret_key").chmod(0o600)

    with pytest.raises(RuntimeError, match="not valid UTF-8"):
        webserver.ensure_secret_key()


def test_stored_secret_key_survives_a_key_file_that_is_not_utf8(state_dir):
    """`_stored_secret_key` promises never to raise: it runs at import, where the only sensible
    answer to a corrupt key is the per-process fallback."""
    (state_dir / "secret_key").write_bytes(b"\xff\xfe not text \x00\n")
    (state_dir / "secret_key").chmod(0o600)

    assert webserver._stored_secret_key() == ""


def test_the_permission_check_is_skipped_rather_than_faked_on_windows(state_dir, mocker):
    """Windows has no POSIX mode bits -- os.stat reports 0666 for an ordinary file -- so the
    bare `st_mode & 0o077` test rejected every file and stopped pregdos-web starting there."""
    (state_dir / "secret_key").write_text("fine-on-windows\n")
    (state_dir / "secret_key").chmod(0o644)
    mocker.patch.object(webserver.portable, "_no_posix_mode_bits", return_value=True)

    note = webserver.ensure_secret_key()

    assert app.secret_key == "fine-on-windows"
    assert "not checked on Windows" in note


def test_session_cookie_is_named_for_pregdos_and_is_http_only():
    """Cookies are scoped by host and ignore the port, so a second Flask app on the same
    machine would otherwise share the default `session` cookie with PregDos."""
    webserver._apply_config()

    assert app.config["SESSION_COOKIE_NAME"] == "pregdos_session"
    assert app.config["SESSION_COOKIE_HTTPONLY"] is True
    assert app.config["SESSION_COOKIE_SAMESITE"] == "Lax"


def test_submit_sbatch_failure_flashes_error(client, tmp_path, mocker, monkeypatch):
    monkeypatch.setenv("PREGDOS_EXECUTOR", "slurm")
    _make_study(tmp_path)
    run_id, run_dir = studies.create_run(tmp_path, "mystudy")
    (run_dir / "topas_field01.txt").write_text("# topas input")

    failed = FakeSbatchResult()
    failed.returncode = 1
    failed.stdout = ""
    failed.stderr = "slurmctld not running"
    mocker.patch("pregdos.executor.subprocess.run", return_value=failed)
    mocker.patch("pregdos.executor.os.geteuid", return_value=1000)

    response = client.post(
        "/submit",
        data={"study_name": "mystudy", "run_id": run_id, "out_files": "topas_field01.txt"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"slurmctld not running" in response.data


# --- POST /convert input validation ---

def _convert_form(tmp_path, overrides=None):
    """Minimal valid /convert form data for a study that exists on disk.

    ``keep_infield`` is part of the minimum: a form with neither it nor a ticked structure
    asks for a run that can produce nothing, and /convert refuses it (#105).
    """
    _make_study(tmp_path)
    data = {
        "study_name": "mystudy",
        "beam_model_name": "beam.csv",
        "material_table_name": "material.txt",
        "nstat": "1000000",
        "output_basename": "topas",
        "keep_infield": "1",
    }
    if overrides:
        data.update(overrides)
    return data


def test_convert_invalid_preset_nstat_flashes_error(client, tmp_path):
    data = _convert_form(tmp_path, {"nstat": "abc"})
    resp = client.post("/convert", data=data, follow_redirects=True)
    assert resp.status_code == 200
    assert b"Invalid number of primaries" in resp.data


def test_convert_invalid_custom_nstat_flashes_error(client, tmp_path):
    data = _convert_form(tmp_path, {"nstat": "custom", "nstat_custom": "notanumber"})
    resp = client.post("/convert", data=data, follow_redirects=True)
    assert resp.status_code == 200
    assert b"Invalid number of primaries" in resp.data


def test_convert_negative_custom_nstat_flashes_error(client, tmp_path):
    data = _convert_form(tmp_path, {"nstat": "custom", "nstat_custom": "-5"})
    resp = client.post("/convert", data=data, follow_redirects=True)
    assert resp.status_code == 200
    assert b"Invalid number of primaries" in resp.data


def test_convert_invalid_basename_flashes_error(client, tmp_path):
    data = _convert_form(tmp_path, {"output_basename": "my.plan"})
    resp = client.post("/convert", data=data, follow_redirects=True)
    assert resp.status_code == 200
    assert b"Invalid output basename" in resp.data


def test_convert_basename_with_spaces_flashes_error(client, tmp_path):
    data = _convert_form(tmp_path, {"output_basename": "my plan"})
    resp = client.post("/convert", data=data, follow_redirects=True)
    assert resp.status_code == 200
    assert b"Invalid output basename" in resp.data


def test_convert_invalid_nstat_creates_no_run_dir(client, tmp_path):
    """Validation happens before anything is created on disk."""
    data = _convert_form(tmp_path, {"nstat": "abc"})
    client.post("/convert", data=data, follow_redirects=True)
    assert studies.list_runs(tmp_path, "mystudy") == []


# --- a selection that can produce nothing (#105) ---

def _nothing_ticked(tmp_path, overrides=None):
    """No structures scored and the in-field scorer switched off -- a run yielding nothing."""
    data = _convert_form(tmp_path, overrides)
    data.pop("keep_infield")
    return data


def test_convert_refuses_a_selection_that_can_produce_nothing(client, tmp_path):
    """No structures *and* no in-field scorer strips every scorer from the TOPAS input, so the
    run would burn its hours to produce neither a dose cube nor any scorer result."""
    resp = client.post("/convert", data=_nothing_ticked(tmp_path), follow_redirects=True)

    assert resp.status_code == 200
    body = resp.data.decode()
    assert "Nothing would be scored" in body
    assert "in-field dose scorer" in body          # names what to tick
    assert studies.list_runs(tmp_path, "mystudy") == []   # refused before anything on disk
    assert "Select structures and dose quantities" in body  # and lands back on the setup page


def test_a_refused_selection_keeps_what_the_user_typed(client, tmp_path):
    """The refusal re-renders setup; silently resetting 10^9 histories to the 10^6 default
    would hand back a run a thousand times shorter than the one that was asked for."""
    data = _nothing_ticked(tmp_path, {"nstat": "1000000000", "output_basename": "recalc"})
    body = client.post("/convert", data=data).data.decode()

    assert 'value="1000000000"\n                     checked' in body
    assert 'name="output_basename" value="recalc"' in body
    # the checkbox shows the state being complained about, rather than quietly fixing it
    assert 'name="keep_infield" value="1"\n               >' in body


def test_convert_accepts_the_in_field_scorer_alone(client, tmp_path, mocker):
    """The case the refusal must not catch: a plain dose recalculation, no structures."""
    mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    resp = client.post("/convert", data=_convert_form(tmp_path), follow_redirects=True)

    assert resp.status_code == 200
    (run_id,) = studies.list_runs(tmp_path, "mystudy")
    text = (studies.run_path(tmp_path, "mystudy", run_id) / "topas_field01.txt").read_text()
    assert "DoseToWater" in text
    # no structures ticked, so no mask pre-pass is set up
    assert not (studies.run_path(tmp_path, "mystudy", run_id) / "structure_mask_prepass.txt").exists()


# --- /convert scorer post-processing (issues #36, #41) ---

# Minimal stand-in for a dicomexport-generated TOPAS file: a SCORER SET UP block holding
# only the in-field DoseToWater scorer, followed by a TIME FEATURES banner.  The two
# banners are what append_scorers() keys off.  The DicomDirectory line and the pasted
# table's path mimic dicomexport echoing its arguments verbatim.
_FAKE_TOPAS_TEMPLATE = (
    '# fake dicomexport output\n'
    '{table_block}'
    's:Ge/World/Type                      = "TsBox"\n'
    's:Ge/World/Material                  = "Air"\n'
    'd:Ge/World/HLX                       = 100 mm\n'
    'd:Ge/World/HLY                       = 100 mm\n'
    'd:Ge/World/HLZ                       = 100 mm\n'
    's:Ge/Patient/Parent                  = "World"\n'
    's:Ge/Patient/Type                    = "TsDicomPatient"\n'
    's:Ge/Patient/DicomDirectory          = "{dicom}"\n'
    'sv:Ge/Patient/DicomModalityTags      = 1 "CT"\n'
    'd:Rt/Plan/IsoCenterX                 = 0 mm\n'
    '\n'
    '##############################################\n'
    '###       S C O R E R    S E T U P         ###\n'
    '##############################################\n'
    's:Sc/Dose/Quantity                   = "DoseToWater"\n'
    's:Sc/Dose/Component                  = "Patient/RTDoseGrid"\n'
    's:Sc/Dose/OutputFile                 = "topas_field1"\n'
    '\n'
    '##############################################\n'
    '###       T I M E   F E A T U R E S        ###\n'
    '##############################################\n'
    'd:Tf/TimelineEnd = 1 ms\n'
)


def _pasted(cwd: Path, path: str) -> str:
    """The block dicomexport >= 2.0 writes for ``-S path``: the file's bytes, one LF."""
    data = (cwd / path).read_bytes()
    return (f"# BEGIN INCLUDE_INLINE: {path} sha256={hashlib.sha256(data).hexdigest()}\n"
            f"{data.decode()}\n# END INCLUDE_INLINE: {path}\n")


def _fake_dicomexport(cmd, *args, **kwargs):
    """subprocess.run side_effect mimicking dicomexport.

    Crucially it honours ``cwd`` and echoes its path arguments into the generated file
    verbatim -- exactly as the real tool does (it performs no path resolution).
    """
    if "--list-config" in cmd:
        # The upload page lists the config dir; a failed /convert redirects there.
        listing = MagicMock(returncode=0, stderr="")
        listing.stdout = json.dumps({"config_dir": "/cfg", "is_shipped_defaults": False,
                                     "beam_models": [], "ct_to_material": []})
        return listing
    cwd = Path(kwargs["cwd"])
    output_base = cmd[-1]
    dicom_arg = cmd[-2]
    material_arg = cmd[cmd.index("-S") + 1]
    (cwd / f"{output_base}_field01.txt").write_text(
        _FAKE_TOPAS_TEMPLATE.format(table_block=_pasted(cwd, material_arg), dicom=dicom_arg)
    )
    result = MagicMock()
    result.returncode = 0
    result.stdout = "ok"
    result.stderr = ""
    return result


def _scorer_form(tmp_path):
    form = _convert_form(tmp_path)
    form.update({"keep_infield": "1", "score_neutron": "CTV", "score_gamma": "CTV"})
    return form


def test_convert_invokes_dicomexport_in_run_dir_with_relative_paths(client, tmp_path, mocker):
    """The "generate where you execute" invariant (#41).

    dicomexport runs with cwd == the run dir and is handed relative paths, so the paths it
    bakes into the TOPAS input are already correct for a TOPAS run started from there.
    """
    mock_run = mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    resp = client.post("/convert", data=_scorer_form(tmp_path), follow_redirects=True)
    assert resp.status_code == 200

    (run_id,) = studies.list_runs(tmp_path, "mystudy")
    run_dir = studies.run_path(tmp_path, "mystudy", run_id)

    cmd = mock_run.call_args[0][0]
    assert mock_run.call_args.kwargs["cwd"] == str(run_dir)
    assert cmd[-2] == "../dicom"
    assert cmd[cmd.index("-S") + 1] == "../material.txt"
    assert "-s" not in cmd          # the table is pasted, never named by includeFile
    assert cmd[cmd.index("-b") + 1] == "../beam.csv"


def test_generated_topas_file_contains_no_absolute_paths(client, tmp_path, mocker):
    """A generated study must survive `mv`, so nothing may reference the studies root."""
    mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    client.post("/convert", data=_scorer_form(tmp_path), follow_redirects=True)

    (run_id,) = studies.list_runs(tmp_path, "mystudy")
    text = (studies.run_path(tmp_path, "mystudy", run_id) / "topas_field01.txt").read_text()

    assert str(tmp_path) not in text
    assert 's:Ge/Patient/DicomDirectory          = "../dicom"' in text
    assert "# BEGIN INCLUDE_INLINE: ../material.txt sha256=" in text


def test_convert_appends_selected_scorers_and_survives_rerun(client, tmp_path, mocker):
    """Selecting multiple quantities for one structure appends those scorer blocks, and a
    re-run of the same study does not silently drop them (regression for issue #36)."""
    mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    form = _scorer_form(tmp_path)

    for run in ("first", "rerun"):
        resp = client.post("/convert", data=form, follow_redirects=True)
        assert resp.status_code == 200, run
        run_id = studies.list_runs(tmp_path, "mystudy")[0]
        text = (studies.run_path(tmp_path, "mystudy", run_id) / "topas_field01.txt").read_text()
        assert "DoseToWater" in text, run       # original in-field scorer preserved …
        assert "DoseEquivNeutron_CTV" in text, run       # … plus both selected out-of-field scorers
        assert "DoseGamma_CTV" in text, run


def test_convert_creates_structure_mask_prepass_from_generated_topas(client, tmp_path, mocker):
    mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    resp = client.post("/convert", data=_scorer_form(tmp_path), follow_redirects=True)
    assert resp.status_code == 200

    (run_id,) = studies.list_runs(tmp_path, "mystudy")
    run_dir = studies.run_path(tmp_path, "mystudy", run_id)
    text = (run_dir / "structure_mask_prepass.txt").read_text()

    assert "includeFile" not in text
    # One vacuum material, not the run's table: the masks are geometry (#175).
    assert "INCLUDE_INLINE" not in text
    assert "uv:Ge/Patient/SchneiderDensityOffset = 1 1e-25" in text
    assert 's:Ge/Patient/DicomDirectory          = "../dicom"' in text
    part = (run_dir / "structure_mask_prepass_01.txt").read_text()
    assert "includeFile = structure_mask_prepass.txt" in part
    assert 'b:Sc/PregDosMask_CTV/SetBinToMinusOneIfNotInRTStructure = "True"' in part
    assert 'sv:Sc/PregDosMask_CTV/OnlyIncludeIfInRTStructure = 1 "CTV"' in part
    assert b"structure_mask_prepass.txt" in resp.data


def test_rerun_creates_a_new_run_dir_and_cannot_inherit_stale_files(client, tmp_path, mocker):
    """Each conversion is isolated in a fresh directory, so a previous run's output can
    never be discovered as if it belonged to this one (#41)."""
    mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    form = _scorer_form(tmp_path)

    client.post("/convert", data=form, follow_redirects=True)
    first_run = studies.list_runs(tmp_path, "mystudy")[0]
    # a stale field file from a conversion that produced more fields
    (studies.run_path(tmp_path, "mystudy", first_run) / "topas_field99.txt").write_text("stale")

    resp = client.post("/convert", data=form, follow_redirects=True)
    runs = studies.list_runs(tmp_path, "mystudy")
    assert len(runs) == 2
    second_dir = studies.run_path(tmp_path, "mystudy", runs[0])
    assert sorted(p.name for p in second_dir.glob("*.txt")) == [
        "structure_mask_prepass.txt", "structure_mask_prepass_01.txt", "topas_field01.txt"]
    assert b"topas_field99.txt" not in resp.data


def test_convert_scorer_failure_is_reported_and_not_successful(client, tmp_path, mocker):
    """If scorer post-processing fails, the user gets a visible error naming the affected
    file and the conversion is not presented as successful (issue #36)."""
    mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    mocker.patch("pregdos.webserver.append_scorers", side_effect=RuntimeError("boom"))

    form = _convert_form(tmp_path)
    form.update({"keep_infield": "1", "score_neutron": "CTV"})
    resp = client.post("/convert", data=form, follow_redirects=True)

    assert resp.status_code == 200
    body = resp.data.decode()
    assert "Scorer post-processing failed" in body   # error names the affected file …
    assert "topas_field01.txt" in body
    assert "Submit Jobs" not in body                 # … and is not treated as success
    # the failed run leaves nothing behind
    assert studies.list_runs(tmp_path, "mystudy") == []


def test_convert_failure_removes_the_run_dir(client, tmp_path, mocker):
    """A dicomexport failure must not leave an empty run directory lying around."""
    def _boom(cmd, *args, **kwargs):
        import subprocess
        raise subprocess.CalledProcessError(1, cmd, stderr="dicomexport exploded")

    mocker.patch("pregdos.webserver.subprocess.run", side_effect=_boom)
    resp = client.post("/convert", data=_convert_form(tmp_path), follow_redirects=True)
    assert b"dicomexport exploded" in resp.data
    assert studies.list_runs(tmp_path, "mystudy") == []


# --- results viewer (#32) ---

_REAL_CSV = Path(__file__).parent / "data" / "topas_field01_neutron_BrainStem.csv"
_REAL_TOPAS = Path(__file__).parent / "data" / "topas_field01.txt"


def _completed_run(tmp_path, study="alpha"):
    """A study with one finished run holding a real scorer CSV."""
    _make_study(tmp_path, study)
    run_id, run_dir = studies.create_run(tmp_path, study)
    for src in (_REAL_CSV, _REAL_TOPAS):
        (run_dir / src.name).write_bytes(src.read_bytes())
    (run_dir / "structure_metrics.json").write_text(json.dumps({
        "patient": {"volume_cm3": 25.0},
        "structures": {
            "BrainStem": {
                "mass_g": 20.0,
                "volume_cm3": 25.0,
                "average_density_g_cm3": 0.8,
            }
        },
    }))
    (run_dir / "topas_field01.exit_code").write_text("0\n")
    (run_dir / "run.json").write_text(json.dumps({
        "backend": "local", "submitted": "2026-07-09T21:05:06",
        "fields": [{"topas_file": "topas_field01.txt", "ident": "1"}],
    }))
    return run_id, run_dir


def test_studies_page_lists_tiles_with_status(client, tmp_path):
    run_id, _ = _completed_run(tmp_path, "alpha")
    _make_study(tmp_path, "beta")  # uploaded, never converted

    resp = client.get("/studies")
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "alpha" in body and run_id in body and "completed" in body
    assert "beta" in body and "not converted yet" in body
    assert ">View</a>" in body                         # the per-run button


def test_studies_page_shows_a_progress_pie_for_a_running_run(client, tmp_path):
    """A running run gets a history-weighted progress pie next to the badge; a completed
    one does not (nothing to show)."""
    import json

    _make_study(tmp_path, "alpha")
    run_id, run_dir = studies.create_run(tmp_path, "alpha")
    # one field, half its histories started
    (run_dir / "topas_field01.txt").write_text(
        "uv:Tf/spotWeight/Values                   = 2 100 100\n")
    (run_dir / "topas_field01.log").write_text(
        "Begin processing for Run: 0, History: 0\n")     # run 0 of 2 -> 50%
    (run_dir / "run.json").write_text(json.dumps({
        "backend": "local", "submitted": "now",
        "fields": [{"topas_file": "topas_field01.txt", "ident": "1"}],
    }))

    body = client.get("/studies").data.decode()
    assert "progress-pie" in body
    assert 'stroke-dasharray="50 100"' in body
    assert "50% of all fields complete" in body          # the title/alt text
    assert "setTimeout" in body                          # auto-refresh while a run is live


def test_jobs_url_redirects_to_studies(client, tmp_path):
    resp = client.get("/jobs")
    assert resp.status_code == 302
    assert "/studies" in resp.headers["Location"]


def test_run_detail_shows_scaled_scorer_results(client, tmp_path):
    run_id, _ = _completed_run(tmp_path)
    resp = client.get(f"/studies/alpha/{run_id}")
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "<code>DoseEquivNeutron</code>" in body and "BrainStem" in body and "Sv" in body
    # 1.049973996636311e-11 Sv * 953656.09 = 1.0013e-05, shown SI-prefixed (~10.01 µSv)
    disp = results.humanize_dose(1.049973996636311e-11 * 953656.0980490245, None, "Sv")
    assert disp["value"] in body and disp["unit"] in body
    assert "under validation" not in body
    assert "Planned fractions unavailable" in body
    assert "spotWeight × fractions" not in body


def test_run_detail_says_when_a_field_got_fewer_threads(client, tmp_path):
    """The note from the memory estimate stays on the run page, not only in a flash (#175)."""
    run_id, run_dir = _completed_run(tmp_path)
    meta = json.loads((run_dir / "run.json").read_text())
    meta["notes"] = ["topas_field01.txt runs on 3 threads instead of 12, to fit the memory"]
    (run_dir / "run.json").write_text(json.dumps(meta))

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert "runs on 3 threads instead of 12, to fit the memory" in body


def test_run_detail_scales_results_to_planned_fraction_count(client, tmp_path):
    run_id, _ = _completed_run(tmp_path)
    dicom_factory.write(tmp_path / "alpha" / studies.DICOM_SUBDIR / "RN.dcm", "RTPLAN", fractions=5)

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    expected = 1.049973996636311e-11 * 953656.0980490245 * 5
    disp = results.humanize_dose(expected, None, "Sv")
    assert "Planned fractions: 5" in body
    assert "total course dose" in body
    assert disp["value"] in body and disp["unit"] in body


def test_run_detail_converts_structure_energy_deposit_to_gy(client, tmp_path):
    run_id, run_dir = _completed_run(tmp_path)
    (run_dir / "topas_field01_proton_primary_CTV.csv").write_text(
        "# TOPAS Version: 4.2.p3\n"
        "# Parameter File: topas_field01.txt\n"
        "# Results for scorer: DoseProtonPrimary_CTV\n"
        '# Filtered by: OnlyIncludeIfInRTStructure = 1 "CTV"\n'
        "# Scored in component: Patient\n"
        "# EnergyDeposit ( MeV ) : Sum   \n"
        "10.0\n"
    )
    (run_dir / "structure_metrics.json").write_text(json.dumps({
        "structures": {
            "CTV": {
                "mass_g": 2.0,
                "volume_cm3": 2.0,
                "average_density_g_cm3": 1.0,
            }
        }
    }))

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    expected = 10.0 * 953656.0980490245 * 1.602176634e-13 / 0.002
    assert "<code>DoseProtonPrimary</code>" in body
    assert "DoseToMedium" in body
    assert "mass-normalized" not in body
    disp = results.humanize_dose(expected, None, "Gy")
    assert disp["value"] in body and disp["unit"] in body


def test_run_detail_corrects_structure_ambient_dose_equivalent_by_volume(client, tmp_path):
    run_id, run_dir = _completed_run(tmp_path)
    (run_dir / "structure_metrics.json").write_text(json.dumps({
        "patient": {"volume_cm3": 1000.0},
        "structures": {
            "BrainStem": {
                "mass_g": 20.0,
                "volume_cm3": 25.0,
                "average_density_g_cm3": 0.8,
            }
        },
    }))

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    # Original fixture value after plan scaling is 1.0013e-05 Sv; volume correction is 40
    # → ~400.5 µSv, shown SI-prefixed.
    disp = results.humanize_dose(1.049973996636311e-11 * 953656.0980490245 * 40.0, None, "Sv")
    assert disp["value"] in body and disp["unit"] in body
    assert "volume-normalized" not in body


def test_run_detail_corrects_structure_dose_to_water_by_volume(client, tmp_path):
    run_id, run_dir = _completed_run(tmp_path)
    (run_dir / "topas_field01_dose_to_water_CTV.csv").write_text(
        "# TOPAS Version: 4.2.p3\n"
        "# Parameter File: topas_field01.txt\n"
        "# Results for scorer: DoseWater_CTV\n"
        '# Filtered by: OnlyIncludeIfInRTStructure = 1 "CTV"\n'
        "# Scored in component: Patient\n"
        "# DoseToWater ( Gy ) : Sum   Standard_Deviation   \n"
        "1.0e-9, 1.0e-10\n"
    )
    # DoseToWater is an intensive dose that TOPAS already divided by the whole patient box,
    # so it is rescaled by the volume ratio V_patient / V_structure (= 100 / 2 = 50), never mass.
    (run_dir / "structure_metrics.json").write_text(json.dumps({
        "patient": {"mass_g": 100.0, "volume_cm3": 100.0},
        "structures": {
            "CTV": {
                "mass_g": 2.0,
                "volume_cm3": 2.0,
                "average_density_g_cm3": 1.0,
                "patient_to_structure_mass_ratio": 50.0,
            }
        },
    }))

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    expected = 1.0e-9 * 953656.0980490245 * 50.0
    assert "<code>DoseWater</code>" in body
    assert "DoseToWater" in body
    assert "volume-normalized" not in body
    disp = results.humanize_dose(expected, None, "Gy")
    assert disp["value"] in body and disp["unit"] in body


def test_run_detail_rejects_structure_dose_to_water_without_component(client, tmp_path):
    run_id, run_dir = _completed_run(tmp_path)
    (run_dir / "topas_field01_dose_to_water_CTV.csv").write_text(
        "# TOPAS Version: 4.2.p3\n"
        "# Parameter File: topas_field01.txt\n"
        "# Results for scorer: DoseWater_CTV\n"
        '# Filtered by: OnlyIncludeIfInRTStructure = 1 "CTV"\n'
        "# DoseToWater ( Gy ) : Sum   Standard_Deviation   \n"
        "1.0e-9, 1.0e-10\n"
    )
    (run_dir / "structure_metrics.json").write_text(json.dumps({
        "patient": {"volume_cm3": 100.0},
        "structures": {"CTV": {"volume_cm3": 2.0}},
    }))

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert "<code>DoseWater</code>" in body
    assert "unusable" in body
    assert "scorer component" in body


def test_run_detail_of_running_job_says_so(client, tmp_path):
    _make_study(tmp_path, "alpha")
    run_id, run_dir = studies.create_run(tmp_path, "alpha")
    (run_dir / "run.json").write_text(json.dumps({
        "backend": "local", "submitted": "now",
        "fields": [{"topas_file": "topas_field01.txt", "ident": "1"}],
    }))
    resp = client.get(f"/studies/alpha/{run_id}")
    assert b"still going" in resp.data


def test_run_detail_shows_cancel_button_for_unfinished_run(client, tmp_path):
    _make_study(tmp_path, "alpha")
    run_id, run_dir = studies.create_run(tmp_path, "alpha")
    (run_dir / "run.json").write_text(json.dumps({
        "backend": "local", "submitted": "now",
        "fields": [{"topas_file": "topas_field01.txt", "ident": "1"}],
    }))

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert "Cancel run" in body
    assert f"/studies/alpha/{run_id}/cancel" in body


def _converted_run(tmp_path, study="alpha"):
    """A run as "Convert another study" leaves it: field inputs, no run.json (#157)."""
    _make_study(tmp_path, study)
    run_id, run_dir = studies.create_run(tmp_path, study)
    (run_dir / "topas_field01.txt").write_text("# field 1\n")
    (run_dir / "topas_field02.txt").write_text("# field 2\n")
    return run_id, run_dir


def test_a_converted_run_that_was_never_submitted_can_be_submitted_from_its_page(client, tmp_path):
    run_id, _ = _converted_run(tmp_path)

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert "not submitted" in body
    assert "Submit run" in body
    assert f"/studies/alpha/{run_id}/submit" in body
    assert "Cancel run" not in body
    assert "Rerun" not in body


def test_submitting_a_converted_run_submits_its_fields(client, tmp_path, mocker, monkeypatch):
    monkeypatch.setenv("PREGDOS_EXECUTOR", "local")
    run_id, run_dir = _converted_run(tmp_path)
    mocker.patch("pregdos.webserver.versions.submit_blocker", return_value=None)
    submit = mocker.patch(
        "pregdos.webserver.executor.submit_run",
        return_value=executor.RunInfo(
            backend=executor.LOCAL, submitted="now",
            fields=[executor.FieldJob("topas_field01.txt", ""), executor.FieldJob("topas_field02.txt", "")],
        ),
    )

    resp = client.post(f"/studies/alpha/{run_id}/submit")

    assert resp.status_code == 302
    submit.assert_called_once_with(run_dir, ["topas_field01.txt", "topas_field02.txt"], None)


def test_submit_route_refuses_a_run_that_was_submitted_already(client, tmp_path, mocker):
    run_id, run_dir = _converted_run(tmp_path)
    (run_dir / "run.json").write_text(json.dumps({
        "backend": "local", "submitted": "now",
        "fields": [{"topas_file": "topas_field01.txt", "ident": "1"}],
    }))
    submit = mocker.patch("pregdos.webserver.executor.submit_run")

    resp = client.post(f"/studies/alpha/{run_id}/submit", follow_redirects=True)

    assert b"submitted already" in resp.data
    submit.assert_not_called()


def test_cancel_run_route_cancels_unfinished_run(client, tmp_path, mocker):
    _make_study(tmp_path, "alpha")
    run_id, run_dir = studies.create_run(tmp_path, "alpha")
    (run_dir / "run.json").write_text(json.dumps({
        "backend": "local", "submitted": "now",
        "fields": [{"topas_file": "topas_field01.txt", "ident": "1"}],
    }))
    cancel = mocker.patch("pregdos.webserver.executor.cancel_run")

    resp = client.post(f"/studies/alpha/{run_id}/cancel", follow_redirects=True)

    assert resp.status_code == 200
    assert b"Cancelled run" in resp.data
    cancel.assert_called_once_with(run_dir)


def test_move_run_up_route_reorders_queued_local_run(client, tmp_path):
    _make_study(tmp_path, "alpha")
    run1, run_dir1 = studies.create_run(tmp_path, "alpha")
    run2, run_dir2 = studies.create_run(tmp_path, "alpha")
    (run_dir1 / "run.json").write_text(json.dumps({
        "backend": "local", "submitted": "2026-07-12T10:00:00",
        "fields": [{"topas_file": "topas_field01.txt", "ident": ""}],
    }))
    (run_dir2 / "run.json").write_text(json.dumps({
        "backend": "local", "submitted": "2026-07-12T10:01:00",
        "fields": [{"topas_file": "topas_field01.txt", "ident": ""}],
    }))

    resp = client.post(f"/studies/alpha/{run2}/move-up")

    info1 = executor.read_run_metadata(run_dir1)
    info2 = executor.read_run_metadata(run_dir2)
    assert resp.status_code == 302
    assert info1 is not None and info1.submitted == "2026-07-12T10:01:00"
    assert info2 is not None and info2.submitted == "2026-07-12T10:00:00"
    assert run1 != run2


def test_rerun_clears_outputs_and_submits_same_inputs(client, tmp_path, mocker, monkeypatch):
    monkeypatch.setenv("PREGDOS_EXECUTOR", "local")
    run_id, run_dir = _completed_run(tmp_path, "alpha")
    (run_dir / "topas_field01.log").write_text("old log")
    (run_dir / rtdose.bundle_name(run_dir)).write_bytes(b"PK old bundle")
    # Masks of either form: TOPAS's own, and PregDos's compact one (#175).
    for mask in ("structure_mask_CTV.bin", "structure_mask_CTV.binheader", "structure_mask_Fetus.npz"):
        (run_dir / mask).write_bytes(b"old mask")
    (run_dir / "structure_mask_prepass_01.txt").write_text("# input, kept\n")
    submit = mocker.patch(
        "pregdos.webserver.executor.submit_run",
        return_value=executor.RunInfo(
            backend=executor.LOCAL,
            submitted="now",
            fields=[executor.FieldJob("topas_field01.txt", "")],
        ),
    )

    resp = client.post(f"/studies/alpha/{run_id}/rerun", follow_redirects=True)

    assert resp.status_code == 200
    submit.assert_called_once_with(run_dir, ["topas_field01.txt"], None)
    assert not (run_dir / "topas_field01.exit_code").exists()
    assert not (run_dir / "topas_field01_neutron_BrainStem.csv").exists()
    assert not (run_dir / "topas_field01.log").exists()
    assert not (run_dir / rtdose.bundle_name(run_dir)).exists()
    assert not list(run_dir.glob("structure_mask_*.bin*")) and not list(run_dir.glob("*.npz"))
    assert (run_dir / "structure_mask_prepass_01.txt").exists()


def test_rerun_refused_when_a_recorded_fields_input_is_missing(client, tmp_path, mocker):
    """Rerun must not delete the record of a field whose input is gone (#166).

    Clearing run.json first and resubmitting the surviving inputs recorded those as the
    whole run, so the export's own missing-input refusal could never fire again and a
    one-field PLAN went out silently where the pre-rerun export had refused.
    """
    run_id, run_dir = _completed_run(tmp_path)
    (run_dir / "run.json").write_text(json.dumps({
        "backend": "local", "submitted": "2026-07-09T21:05:06",
        "fields": [
            {"topas_file": "topas_field01.txt", "ident": "1"},
            {"topas_file": "topas_field02.txt", "ident": "2"},   # its input has been removed
        ],
    }))
    # Both fields finished, so the run is COMPLETED and rerunning is offered.
    (run_dir / "topas_field02.exit_code").write_text("0\n")
    submit = mocker.patch("pregdos.webserver.executor.submit_run")

    resp = client.post(f"/studies/alpha/{run_id}/rerun", follow_redirects=True)

    assert resp.status_code == 200
    assert b"Cannot rerun" in resp.data and b"field(s) 2" in resp.data
    submit.assert_not_called()
    # The record of the missing field, and the outputs that are its only remaining trace,
    # must still be there for the export's refusal to keep working.
    assert results.recorded_fields(run_dir) == {1, 2}
    assert (run_dir / "topas_field01.exit_code").exists()
    assert (run_dir / results.RUN_METADATA).exists()


def test_run_detail_unparseable_csv_warns_not_500(client, tmp_path):
    run_id, run_dir = _completed_run(tmp_path)
    (run_dir / "broken.csv").write_text("# nothing useful\n")
    resp = client.get(f"/studies/alpha/{run_id}")
    assert resp.status_code == 200
    assert b"Could not read scorer output" in resp.data
    assert b"<code>DoseEquivNeutron</code>" in resp.data   # the good CSV still renders


def test_run_detail_missing_run_redirects(client, tmp_path):
    _make_study(tmp_path, "alpha")
    resp = client.get("/studies/alpha/run_20260101_000000", follow_redirects=True)
    assert b"Run directory not found" in resp.data


def test_report_csv_download(client, tmp_path):
    run_id, _ = _completed_run(tmp_path)
    resp = client.get(f"/studies/alpha/{run_id}/report.csv")
    assert resp.status_code == 200
    assert resp.mimetype == "text/csv"
    assert "attachment" in resp.headers["Content-Disposition"]
    assert resp.headers["Cache-Control"] == "no-store"
    body = resp.data.decode()
    assert "DoseEquivNeutron_BrainStem" in body and "NeutronDoseEquivalent" in body
    assert "# PregDos Dose Report" in body
    assert "# PregDos" in body and "# TOPAS" in body
    assert "# Material table,unavailable" in body
    assert "issue #50" in body


def test_reports_show_what_the_run_was_converted_with(client, tmp_path):
    from pregdos import provenance
    from tests.test_provenance import FIELD

    run_id, run_dir = _completed_run(tmp_path)
    info = executor.read_run_metadata(run_dir)
    info.conversion = provenance.parse(FIELD)
    executor._write_run_metadata(run_dir, info)

    rows = list(csv.reader(io.StringIO(client.get(f"/studies/alpha/{run_id}/report.csv").data.decode())))

    assert ["# dicomexport", "2.0.0"] in rows                        # the one that converted
    assert ["# Beam model", "DCPT_beam_model__v5.csv"] in rows
    assert ["# Also included", "materials.txt (e49e842b)"] in rows
    assert ["# Material overrides", "Hip implant=ImplantSteel; BODY=G4_WATER"] in rows
    assert ["# Spot mode", "sources, 10 batches"] in rows
    assert ["# dicomexport dir", "/etc/dicomexport (--config-dir)"] in rows
    pdf = client.get(f"/studies/alpha/{run_id}/report.pdf")
    assert pdf.status_code == 200 and pdf.data.startswith(b"%PDF")


def test_reports_say_unavailable_for_a_run_without_a_record(client, tmp_path):
    run_id, _ = _completed_run(tmp_path)
    rows = list(csv.reader(io.StringIO(client.get(f"/studies/alpha/{run_id}/report.csv").data.decode())))
    assert ["# Material overrides", "unavailable"] in rows


def test_reports_show_saved_material_filename_and_short_hash(client, tmp_path):
    run_id, run_dir = _completed_run(tmp_path)
    info = executor.read_run_metadata(run_dir)
    info.material_table = "HUtoMaterialSite.txt"
    info.material_table_sha256 = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    executor._write_run_metadata(run_dir, info)
    # A different file on disk must not replace the recorded submission-time identity.
    (run_dir.parent / info.material_table).write_bytes(b"changed")

    response = client.get(f"/studies/alpha/{run_id}/report.csv")
    rows = list(csv.reader(io.StringIO(response.data.decode())))
    assert ["# Material table", "HUtoMaterialSite.txt (ba7816bf)"] in rows

    response = client.get(f"/studies/alpha/{run_id}/report.pdf")
    assert response.status_code == 200
    assert response.data.startswith(b"%PDF")


def test_report_csv_includes_units_row_before_results(client, tmp_path):
    run_id, _ = _completed_run(tmp_path)
    rows = list(csv.reader(io.StringIO(client.get(f"/studies/alpha/{run_id}/report.csv").data.decode())))

    header_index = next(i for i, row in enumerate(rows) if row and row[0] == "scorer")
    assert rows[header_index] == [
        "scorer", "structure", "quantity", "field", "field_name", "unit",
        "dose", "dose_uncertainty", "simulated_histories", "scale_factor",
        "mass_normalized", "volume_normalized", "structure_volume_cm3", "structure_mass_g",
        "structure_average_density_g_cm3", "status",
    ]
    assert rows[header_index + 1] == [
        "units", "", "", "", "", "Gy or Sv", "Gy or Sv", "Gy or Sv", "1", "1",
        "", "", "cm3", "g", "g/cm3", "",
    ]
    assert rows[header_index + 2][0] == "DoseEquivNeutron_BrainStem"


def test_report_csv_includes_fraction_count_and_course_scaled_dose(client, tmp_path):
    run_id, _ = _completed_run(tmp_path)
    dicom_factory.write(tmp_path / "alpha" / studies.DICOM_SUBDIR / "RN.dcm", "RTPLAN", fractions=5)

    body = client.get(f"/studies/alpha/{run_id}/report.csv").data.decode()

    expected = 1.049973996636311e-11 * 953656.0980490245 * 5
    assert "# Fractions,5" in body
    assert repr(expected) in body


def test_report_csv_marks_nan_rows_unusable(client, tmp_path):
    run_id, run_dir = _completed_run(tmp_path)
    (run_dir / "old.csv").write_text(
        "# Parameter File: topas_field01.txt\n"
        "# Results for scorer: AmBDose_Fetus\n"
        "# AmbientDoseEquivalent ( Sv ) : Sum   Standard_Deviation   \n"
        "-nan, 1e-15\n"
    )
    body = client.get(f"/studies/alpha/{run_id}/report.csv").data.decode()
    assert "DoseEquivNeutron_Fetus" in body and "4.2.3" in body   # flagged, not rendered as a dose

    page = client.get(f"/studies/alpha/{run_id}").data.decode()
    assert "unusable" in page
    assert "-nan" not in page and "nan," not in page


def test_report_pdf_download(client, tmp_path):
    run_id, _ = _completed_run(tmp_path)
    resp = client.get(f"/studies/alpha/{run_id}/report.pdf")
    assert resp.status_code == 200
    assert resp.mimetype == "application/pdf"
    assert "attachment" in resp.headers["Content-Disposition"]
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.data.startswith(b"%PDF-")
    assert b"/Title (PregDos Report)" in resp.data


def test_canonical_package_version_uses_direct_url_vcs_commit(monkeypatch):
    from pregdos import versions

    class FakeDistribution:
        def read_text(self, name):
            assert name == "direct_url.json"
            return json.dumps({
                "url": "https://github.com/nbassler/dicomexport",
                "vcs_info": {
                    "commit_id": "84860f304ad1eab006364911d16095e3cf18542f",
                    "vcs": "git",
                },
            })

    monkeypatch.setattr(versions, "package_version", lambda name: "1.4.4")
    monkeypatch.setattr(versions.importlib.metadata, "distribution", lambda name: FakeDistribution())

    assert versions.canonical_package_version("dicomexport") == "1.4.4+g84860f30"


def test_canonical_package_version_survives_unreadable_direct_url(monkeypatch):
    from pregdos import versions

    class FakeDistribution:
        def read_text(self, name):
            assert name == "direct_url.json"
            raise OSError("metadata unavailable")

    monkeypatch.setattr(versions, "package_version", lambda name: "1.4.4")
    monkeypatch.setattr(versions.importlib.metadata, "distribution", lambda name: FakeDistribution())

    assert versions.canonical_package_version("dicomexport") == "1.4.4"


def test_report_pdf_uncertainty_uses_readable_si_prefix():
    from pregdos import report_pdf

    assert report_pdf._format_uncertainty(0.006, "Gy", "Gy", "0.006") == "± 6 mGy"
    assert report_pdf._format_uncertainty(5e-7, "Sv", "µSv", "0.5") == "± 0.5 µSv"


def test_report_pdf_missing_run_redirects(client, tmp_path):
    _make_study(tmp_path, "alpha")
    resp = client.get("/studies/alpha/run_20260101_000000/report.pdf", follow_redirects=True)
    assert b"Run directory not found" in resp.data


def _pdf_bullets(monkeypatch, quantity):
    """Build a report and capture the (text, markdown) of every Notes bullet."""
    from pregdos import report_pdf

    calls = []
    original = report_pdf.ReportPDF.bullet

    def spy(self, text, *, markdown=False):
        calls.append((text, markdown))
        return original(self, text, markdown=markdown)

    monkeypatch.setattr(report_pdf.ReportPDF, "bullet", spy)
    groups = [{
        "scorer": "S", "structure": "CTV", "quantity": quantity, "unit": "Gy",
        "display_quantity": reporting.display_quantity(quantity, "", "Gy"),
        "rows": [{"field": 1, "field_name": "", "quantity": quantity, "unit": "Gy",
                  "sum": 1.0, "sd": 0.1, "problem": None, "simulated_histories": 1000}],
        "total_sum": 1.0, "total_sd": 0.1, "n_fields": 1,
    }]
    report_pdf.build_report_pdf(
        study="s", run_id="run_x", groups=groups, warnings=[], plan_fractions=30,
        generated_at="now",
        provenance={"pregdos": "0.5", "topas": "4", "dicomexport": "1", "geant4": "11"},
    )
    return calls


def test_pdf_dose_to_water_note_only_when_scorer_present(monkeypatch):
    with_dtw = _pdf_bullets(monkeypatch, "DoseToWater")
    dtw_notes = [(t, md) for t, md in with_dtw if "DoseToWater is" in t]
    assert len(dtw_notes) == 1
    text, markdown = dtw_notes[0]
    assert markdown is True
    assert "**physical**" in text  # rendered bold in the PDF


def test_pdf_dose_to_water_note_absent_without_scorer(monkeypatch):
    without = _pdf_bullets(monkeypatch, "AmbientDoseEquivalent")
    assert not any("DoseToWater is" in t for t, _ in without)




def _csv_body_for_quantity(client, tmp_path, monkeypatch, quantity):
    """Render the CSV report for a run whose only scorer has the given quantity."""
    from pregdos import webserver

    _make_study(tmp_path, "alpha")
    run_id, _ = studies.create_run(tmp_path, "alpha")
    row = {
        "scorer": "S", "structure": "CTV", "quantity": quantity, "unit": "Gy",
        "display_quantity": reporting.display_quantity(quantity, "", "Gy"),
        "field": 1, "field_name": "", "sum": 1.0, "sd": 0.1, "problem": None,
        "scale": 1.0, "simulated_histories": 1000, "raw_sum": 1.0,
        "structure_mass_normalized": False, "structure_volume_normalized": False,
        "structure_volume_cm3": None, "structure_mass_g": None,
        "structure_average_density_g_cm3": None,
    }
    monkeypatch.setattr(webserver.reporting, "result_rows",
                        lambda run_dir, study, root: ([row], [], 30))
    return client.get(f"/studies/alpha/{run_id}/report.csv").data.decode()


def test_csv_dose_to_water_note_only_when_scorer_present(client, tmp_path, monkeypatch):
    body = _csv_body_for_quantity(client, tmp_path, monkeypatch, "DoseToWater")
    assert "the proton RBE of 1.1" in body


def test_csv_dose_to_water_note_absent_without_scorer(client, tmp_path, monkeypatch):
    body = _csv_body_for_quantity(client, tmp_path, monkeypatch, "AmbientDoseEquivalent")
    assert "the proton RBE of 1.1" not in body


def test_csv_reports_the_rtplan_uid(client, tmp_path):
    """The `# Study` line is only the upload's filename, so on its own the report cannot be
    tied back to a plan in the TPS."""
    run_id, _ = _completed_run(tmp_path)
    body = client.get(f"/studies/alpha/{run_id}/report.csv").data.decode()
    assert "# RTPLAN UID,1.2.246.352.71.5.37402163639.265919.20240227185649" in body


def test_csv_rtplan_uid_says_unavailable_when_it_cannot_be_read(client, tmp_path, monkeypatch):
    body = _csv_body_for_quantity(client, tmp_path, monkeypatch, "DoseToWater")
    assert "# RTPLAN UID,unavailable" in body


def test_pdf_reports_the_rtplan_uid_at_full_width(monkeypatch):
    """A UID does not fit a half-width value cell, and `_clip` would truncate it into
    something that still looks like a UID but identifies nothing.  It gets its own row."""
    from pregdos import report_pdf

    calls = []
    original = report_pdf.ReportPDF.kv_table

    def spy(self, items, cols=2, **kwargs):
        calls.append((items, cols))
        return original(self, items, cols=cols, **kwargs)

    monkeypatch.setattr(report_pdf.ReportPDF, "kv_table", spy)
    uid = "1.2.246.352.71.5.37402163639.265919.20240227185649"
    report_pdf.build_report_pdf(
        study="s", run_id="run_x", groups=[], warnings=[], plan_fractions=30,
        generated_at="now", provenance={}, plan_uid=uid,
    )
    uid_rows = [(items, cols) for items, cols in calls if items == [("RTPLAN UID", uid)]]
    assert len(uid_rows) == 1
    assert uid_rows[0][1] == 1          # full width, so the UID is never clipped




# --- grouping and per-scorer totals ---

def _row(
    scorer: str = "S",
    field: int = 1,
    total: float | None = 1.0,
    sd: float | None = 0.1,
    problem: str | None = None,
    unit: str = "Gy",
):
    return {"scorer": scorer, "structure": "CTV", "quantity": "DoseToMedium", "unit": unit,
            "field": field, "field_name": f"Field {field}", "sum": total, "sd": sd,
            "problem": problem, "raw_sum": total, "scale": 1.0, "structure_mass_normalized": False,
            "structure_volume_normalized": False,
            "csv_name": "x.csv"}


def test_group_rows_totals_fields_and_adds_sd_in_quadrature():
    from pregdos.reporting import group_rows
    groups = group_rows([_row(field=2, total=2.0, sd=0.3), _row(field=1, total=1.0, sd=0.4)])
    assert len(groups) == 1
    g = groups[0]
    assert [r["field"] for r in g["rows"]] == [1, 2]        # sorted by field within the scorer
    assert g["total_sum"] == pytest.approx(3.0)
    # independent Monte Carlo runs: sqrt(0.4^2 + 0.3^2) = 0.5, NOT 0.7
    assert g["total_sd"] == pytest.approx(0.5)


def test_group_rows_sorts_by_scorer_then_field():
    from pregdos.reporting import group_rows
    groups = group_rows([_row(scorer="Zeta", field=1), _row(scorer="Alpha", field=2),
                          _row(scorer="Alpha", field=1)])
    assert [g["scorer"] for g in groups] == ["Alpha", "Zeta"]
    assert [r["field"] for r in groups[0]["rows"]] == [1, 2]


def test_no_total_for_a_single_field():
    from pregdos.reporting import group_rows
    (g,) = group_rows([_row(field=1)])
    assert g["total_sum"] is None       # a "total" of one row is just noise


def test_no_total_when_any_field_is_unusable():
    """A partial sum over fields would understate the dose while looking authoritative."""
    from pregdos.reporting import group_rows
    (g,) = group_rows([_row(field=1, total=1.0), _row(field=2, total=None, problem="NaN Sum")])
    assert g["total_sum"] is None
    assert g["n_fields"] == 2


def test_total_sd_absent_when_a_field_lacks_one():
    from pregdos.reporting import group_rows
    (g,) = group_rows([_row(field=1, sd=0.1), _row(field=2, sd=None)])
    assert g["total_sum"] == pytest.approx(2.0)
    assert g["total_sd"] is None


def test_run_detail_renders_a_total_row(client, tmp_path):
    run_id, run_dir = _completed_run(tmp_path)
    _second_field_csv(run_dir)           # a second field, so the group gets a total
    body = client.get(f"/studies/alpha/{run_id}").data.decode()
    assert "All 2 fields" in body
    assert "scorer-total" in body


def _second_field_csv(run_dir, param_file="topas_field02.txt"):
    (run_dir / "topas_field02_neutron_BrainStem.csv").write_text(
        f"# Parameter File: {param_file}\n"
        "# Results for scorer: AmBDose_BrainStem\n"
        '# Filtered by: OnlyIncludeParticlesNamed = 1 "neutron"\n'
        '# Filtered by: OnlyIncludeIfInRTStructure = 1 "BrainStem"\n'
        "# Scored in component: Patient\n"
        "# AmbientDoseEquivalent ( Sv ) : Sum   Standard_Deviation   \n"
        "2.0e-11, 1.0e-15\n"
    )
    (run_dir / param_file).write_bytes(_REAL_TOPAS.read_bytes())


def test_report_csv_includes_all_field_totals(client, tmp_path):
    run_id, run_dir = _completed_run(tmp_path)
    _second_field_csv(run_dir)
    body = client.get(f"/studies/alpha/{run_id}/report.csv").data.decode()
    assert "ALL," in body and "sum over 2 fields" in body
    assert "quadrature" in body          # the caveat travels with the data


def test_no_total_when_two_csvs_share_a_field(client, tmp_path):
    """`IfOutputFileAlreadyExists = Increment` re-runs a field into `..._1.csv`.  Summing the
    two would double-count that field."""
    from pregdos.reporting import group_rows
    (g,) = group_rows([_row(field=1, total=1.0), _row(field=1, total=1.0)])
    assert g["total_sum"] is None
    assert g["n_fields"] == 2


# --- delete study ---

def test_delete_study_removes_everything(client, tmp_path, mocker):
    _completed_run(tmp_path, "alpha")
    _make_study(tmp_path, "beta")
    cancel = mocker.patch("pregdos.webserver.executor.cancel_run")

    resp = client.post("/studies/alpha/delete", follow_redirects=True)
    assert resp.status_code == 200
    assert b"Deleted study alpha" in resp.data
    assert studies.list_studies(tmp_path) == ["beta"]
    cancel.assert_not_called()          # the run had finished


def test_delete_study_cancels_an_unfinished_run(client, tmp_path, mocker):
    """A TOPAS job left running would keep writing into a directory we just removed."""
    _make_study(tmp_path, "alpha")
    run_id, run_dir = studies.create_run(tmp_path, "alpha")
    (run_dir / "run.json").write_text(json.dumps({
        "backend": "local", "submitted": "now",
        "fields": [{"topas_file": "topas_field01.txt", "ident": "999"}],
    }))
    cancel = mocker.patch("pregdos.webserver.executor.cancel_run")

    resp = client.post("/studies/alpha/delete", follow_redirects=True)
    assert b"Cancelled 1 unfinished run" in resp.data
    cancel.assert_called_once()
    assert studies.list_studies(tmp_path) == []


def test_delete_unknown_study_flashes(client, tmp_path):
    resp = client.post("/studies/ghost/delete", follow_redirects=True)
    assert b"Study not found" in resp.data


def test_delete_is_not_reachable_by_get(client, tmp_path):
    """A GET must never destroy anything -- crawlers, prefetchers and history all issue GETs.

    /studies/<study>/delete is POST-only, so on GET it falls through to run_detail with
    run_id="delete", which the run-id validator rejects.  Either way, nothing is removed.
    """
    _make_study(tmp_path, "alpha")
    resp = client.get("/studies/alpha/delete", follow_redirects=True)
    assert resp.status_code == 200
    assert b"Run directory not found" in resp.data
    assert studies.list_studies(tmp_path) == ["alpha"]


# --- Models smoke tests ---

def test_conversion_parameters_defaults():
    p = ConversionParameters(
        study_name="mystudy",
        run_dir="/studies/mystudy/run_20260101_000000",
        dicom_rel="../dicom",
        beam_model_rel="../beam.csv",
        material_table_rel="../material.txt",
        output_basename="topas",
    )
    assert p.field_nr is None
    assert p.nstat is None


def test_conversion_result_fields():
    r = ConversionResult(
        out_files=["topas_field01.txt"],
        study_name="mystudy",
        run_id="run_20260101_000000",
    )
    assert r.out_files == ["topas_field01.txt"]
    assert r.selected_structures == []
    assert r.stdout is None


# --- RTDOSE export for a TPS (issue #62) ---

def test_rtdose_bundle_is_refused_while_the_run_is_unfinished(client, tmp_path):
    """A partial run would sum only the cubes that exist, yielding a PLAN dose missing fields."""
    _make_study(tmp_path, "alpha")
    run_id, run_dir = studies.create_run(tmp_path, "alpha")
    (run_dir / "run.json").write_text(json.dumps({
        "backend": "local", "submitted": "now",
        "fields": [{"topas_file": "topas_field01.txt", "ident": "1"}],
    }))
    (run_dir / "topas_field01.dcm").write_bytes(b"cube")     # a cube exists, but the run does not

    resp = client.get(f"/studies/alpha/{run_id}/rtdose", follow_redirects=True)

    assert b"must finish" in resp.data
    assert not (run_dir / rtdose.bundle_name(run_dir)).exists()


def test_rtdose_bundle_is_built_on_demand_and_served_under_the_study_and_run(client, tmp_path, mocker):
    """The Eclipse users tell bundles apart by the name (#156, #158): the same scheme as the
    run's other downloads, and kept out of shared caches like them."""
    run_id, run_dir = _completed_run(tmp_path)
    (run_dir / "topas_field01.dcm").write_bytes(b"cube")

    def fake_export(target):
        (Path(target) / rtdose.bundle_name(target)).write_bytes(b"PK\x03\x04bundle")
        return [Path(target) / rtdose.bundle_name(target)], []

    export = mocker.patch("pregdos.webserver.rtdose.ensure_dose_export", side_effect=fake_export)

    resp = client.get(f"/studies/alpha/{run_id}/rtdose")

    assert resp.status_code == 200
    assert resp.data == b"PK\x03\x04bundle"
    export.assert_called_once()
    expected = webserver._download_name("alpha", run_id, "_rtdose.zip")
    assert expected == f"alpha__{run_id}_rtdose.zip" == rtdose.bundle_name(run_dir)
    assert f'filename={expected}' in resp.headers["Content-Disposition"]
    assert resp.headers["Cache-Control"] == "no-store"


def test_rtdose_bundle_reports_why_it_could_not_be_built(client, tmp_path, mocker):
    """A study with no clinical RTDOSE to clone must flash, not 500."""
    run_id, run_dir = _completed_run(tmp_path)
    (run_dir / "topas_field01.dcm").write_bytes(b"cube")
    mocker.patch("pregdos.webserver.rtdose.ensure_dose_export",
                 return_value=([], ["study needs both an RTPLAN and a clinical RTDOSE"]))

    resp = client.get(f"/studies/alpha/{run_id}/rtdose", follow_redirects=True)

    assert resp.status_code == 200
    assert b"Could not build the RTDOSE export" in resp.data


def test_run_page_offers_the_export_only_when_a_cube_exists(client, tmp_path):
    run_id, run_dir = _completed_run(tmp_path)
    body = client.get(f"/studies/alpha/{run_id}").data
    assert f"/studies/alpha/{run_id}/rtdose".encode() not in body
    assert b"Download dose for TPS" not in body

    (run_dir / "topas_field01.dcm").write_bytes(b"cube")
    body = client.get(f"/studies/alpha/{run_id}").data
    assert f"/studies/alpha/{run_id}/rtdose".encode() in body
    assert b"RTDOSE" in body
    assert b"RTDOSE for TPS" not in body
    assert b"Download dose for TPS" not in body


# --- a dose-only run: no structures ticked (#105) ---

def _dose_only_run(tmp_path, study="alpha"):
    """A finished run holding an in-field dose cube and no scorer CSV at all.

    What a user gets when they want a plain dose recalculation and tick no structures.
    """
    _make_study(tmp_path, study)
    run_id, run_dir = studies.create_run(tmp_path, study)
    (run_dir / _REAL_TOPAS.name).write_bytes(_REAL_TOPAS.read_bytes())
    (run_dir / "topas_field01.dcm").write_bytes(b"cube")
    (run_dir / "topas_field01.exit_code").write_text("0\n")
    (run_dir / "run.json").write_text(json.dumps({
        "backend": "local", "submitted": "2026-09-15T10:00:00",
        "fields": [{"topas_file": "topas_field01.txt", "ident": "1"}],
    }))
    return run_id, run_dir


def test_a_dose_only_run_offers_its_dose_instead_of_reporting_as_empty(client, tmp_path):
    """The #105 failure: the RTDOSE button lived inside the `groups` branch, so a run with no
    scorer rows could not reach it and said "No scorer output found" about a run that did
    exactly what was asked of it."""
    run_id, run_dir = _dose_only_run(tmp_path)

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert "No scorer output found in this run" not in body
    assert "No structure scorers were selected" in body
    assert f"/studies/alpha/{run_id}/rtdose" in body
    assert rtdose.bundle_name(run_dir) in body       # named, since the import needs it
    # The CSV and PDF summarise structure scorers, so with none they would be empty reports.
    assert f"/studies/alpha/{run_id}/report.csv" not in body
    assert f"/studies/alpha/{run_id}/report.pdf" not in body


def test_a_run_with_neither_scorers_nor_a_cube_still_reports_as_empty(client, tmp_path):
    """The other half: "nothing came out of this run" must still be sayable."""
    run_id, run_dir = _dose_only_run(tmp_path)
    (run_dir / "topas_field01.dcm").unlink()

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert "No scorer output found in this run" in body
    assert f"/studies/alpha/{run_id}/rtdose" not in body


def test_a_dose_only_run_names_the_export_uids_once_it_has_been_built(client, tmp_path):
    """The UIDs are minted when the export is written, which is on first download -- so the
    page promises them rather than inventing them, and names them once they exist."""
    run_id, run_dir = _dose_only_run(tmp_path)

    body = client.get(f"/studies/alpha/{run_id}").data.decode()
    assert "built the first time it is downloaded" in body

    stem = rtdose.bundle_stem(run_dir)
    plans = []
    with zipfile.ZipFile(run_dir / rtdose.bundle_name(run_dir), "w") as zf:
        zf.comment = rtdose.BUNDLE_LAYOUT
        for folder, label in (("1_dose_plan", "Brain_MCDose"), ("2_dose_fields", "Brain_MCDoseF")):
            plan_path = dicom_factory.write(tmp_path / f"{label}.dcm", "RTPLAN")
            plan = pydicom.dcmread(plan_path)
            plan.RTPlanLabel = label
            plan.save_as(plan_path)
            zf.write(plan_path, f"{stem}/{folder}/rtplan.dcm")
            plans.append(plan)

    body = client.get(f"/studies/alpha/{run_id}").data.decode()
    for plan, folder in zip(plans, ("1_dose_plan", "2_dose_fields")):
        assert str(plan.RTPlanLabel) in body
        assert str(plan.SOPInstanceUID) in body
        assert f"{folder}/" in body


def test_a_dose_only_run_that_is_still_going_says_so(client, tmp_path):
    """A cube from the first finished field must not turn into a download offer: the plan dose
    would silently omit every field that has not run."""
    run_id, run_dir = _dose_only_run(tmp_path)
    (run_dir / "topas_field01.exit_code").unlink()

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert "No results yet" in body
    assert f"/studies/alpha/{run_id}/rtdose" not in body


def test_a_run_whose_scorers_produced_nothing_is_not_called_dose_only(client, tmp_path):
    """`groups` is empty both when no structures were ticked and when a requested scorer's CSV
    is missing, so the page must not infer the first from the second (Copilot on #105)."""
    run_id, run_dir = _dose_only_run(tmp_path)
    # the marker convert() writes when at least one structure was ticked
    (run_dir / structure_metrics.MASK_PREPASS_FILE).write_text("prepass\n")

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert "No structure scorers were selected" not in body
    assert "Structure scorers were requested, but no results could be read" in body
    assert f"/studies/alpha/{run_id}/rtdose" in body        # the cube is still exportable


def test_a_completed_run_missing_a_cube_says_the_export_is_incomplete(client, tmp_path):
    """COMPLETED means every field exited cleanly, not that every field wrote a cube. The plan
    dose would sum only what exists while still calling itself the whole course."""
    run_id, run_dir = _dose_only_run(tmp_path)
    (run_dir / "topas_field02.txt").write_text("a second field, whose cube never appeared\n")

    # collapse the template's line wrapping before matching on a sentence
    body = " ".join(client.get(f"/studies/alpha/{run_id}").data.decode().split())

    assert "The dose export is unavailable for this run" in body
    assert "Field 2 of this run has no dose cube, or no TOPAS input." in " ".join(body.split())
    # no button, because the export would refuse
    assert f"/studies/alpha/{run_id}/rtdose" not in body


def test_a_complete_run_does_not_claim_to_be_incomplete(client, tmp_path):
    run_id, run_dir = _dose_only_run(tmp_path)
    body = client.get(f"/studies/alpha/{run_id}").data.decode()
    assert "This export would be incomplete" not in body


def test_downloading_an_incomplete_export_is_refused(client, tmp_path):
    """The /rtdose URL is reachable without rendering the page, so hiding the button is not
    the guarantee -- rtdose.postprocess refusing the set is."""
    run_id, run_dir = _dose_only_run(tmp_path)
    (run_dir / "topas_field02.txt").write_text("second field, no cube\n")

    resp = client.get(f"/studies/alpha/{run_id}/rtdose", follow_redirects=True)

    assert resp.status_code == 200
    assert b"produced no dose cube" in resp.data
    assert b"describing itself as the whole course" in resp.data
    assert not (run_dir / "rtdose_eclipse_import.zip").exists()


# --- studies-root resolution (issue #71) ---

def test_work_dir_prefers_pregdos_work_dir(monkeypatch):
    from pregdos import webserver

    monkeypatch.setenv("PREGDOS_WORK_DIR", "/data/pregdos")
    assert webserver._resolve_work_dir() == "/data/pregdos"


def test_work_dir_default_is_persistent_var_tmp(monkeypatch):
    """Default is /var/tmp (persistent, auto-reaped) -- never the RAM-backed /tmp (issue #71)."""
    from pregdos import webserver

    monkeypatch.delenv("PREGDOS_WORK_DIR", raising=False)
    resolved = webserver._resolve_work_dir()
    assert resolved == "/var/tmp/pregdos"
    assert not resolved.startswith("/tmp/")


# --- full-run archive ---

def test_full_run_archive_zips_every_file(client, tmp_path):
    """The archive holds every file in the run, nested under a <run_id>/ folder."""
    run_id, run_dir = _completed_run(tmp_path, "alpha")
    (run_dir / "sub").mkdir()
    (run_dir / "sub" / "nested.txt").write_text("deep")

    resp = client.get(f"/studies/alpha/{run_id}/archive")
    assert resp.status_code == 200
    assert resp.mimetype == "application/zip"
    assert f"alpha__{run_id}.zip" in resp.headers["Content-Disposition"]
    assert resp.headers["Cache-Control"] == "no-store"  # patient DICOM must not be cached

    with zipfile.ZipFile(io.BytesIO(resp.data)) as zf:
        names = set(zf.namelist())
        assert f"{run_id}/run.json" in names
        assert f"{run_id}/sub/nested.txt" in names
        assert zf.read(f"{run_id}/sub/nested.txt") == b"deep"


def test_archive_keeps_each_mask_complete_during_compaction(client, tmp_path):
    """Compact both masks after the ZIP has started sending the first raw one."""
    run_id, run = _completed_run(tmp_path)
    (run / structure_metrics.PREPASS_FILE).write_text("# shared\n")
    for name in ("A", "B"):
        (run / f"structure_mask_{name}.bin").write_bytes(b"\0" * 32)
        (run / f"structure_mask_{name}.binheader").write_bytes(b"header")
    (run / "structure_mask_B.tmp.npz").write_bytes(b"unfinished")
    (run / "structure_metrics.json.tmp").write_bytes(b"unfinished")

    resp = client.get(f"/studies/alpha/{run_id}/archive", buffered=False)
    blocks = []
    compacted = False
    for block in resp.response:
        blocks.append(block)
        if not compacted and b"structure_mask_A.bin" in block:
            with structure_metrics.metrics_lock(run):
                for name in ("A", "B"):
                    structure_metrics._read_mask(run, name, (1, 2, 2))
            compacted = True

    assert compacted
    with zipfile.ZipFile(io.BytesIO(b"".join(blocks))) as zf:
        assert zf.testzip() is None
        assert zf.read(f"{run_id}/structure_mask_A.bin") == b"\0" * 32
        assert zf.read(f"{run_id}/structure_mask_A.binheader") == b"header"
        assert zf.read(f"{run_id}/structure_mask_B.npz") == (run / "structure_mask_B.npz").read_bytes()
        assert all(".tmp" not in name and "structure_mask_B.bin" not in name for name in zf.namelist())


def test_full_run_archive_missing_run_redirects(client, tmp_path):
    resp = client.get("/studies/alpha/nope/archive", follow_redirects=False)
    assert resp.status_code == 302


# --- issue #79: the task page refreshes a fragment, not the whole document ---

def test_a_field_with_nothing_done_yet_says_initialising(client, tmp_path):
    """Not "spot 0/659 · 0/19,990 histories" under a bar stuck at 0 while TOPAS sets up (#144)."""
    run_id, run_dir = _completed_run(tmp_path)
    (run_dir / "topas_field01.exit_code").unlink()          # running ...
    (run_dir / "topas_field01.log").write_text("TOPAS is loading the CT\n")   # ... started, nothing done

    html = client.get(f"/studies/alpha/{run_id}/progress").get_json()["html"]

    assert "initialising…" in html
    assert "0/19,990 histories" not in html


def test_a_field_topas_has_not_started_says_waiting(client, tmp_path):
    """Behind the fields before it, or in the SLURM queue: not initialising."""
    run_id, run_dir = _completed_run(tmp_path)
    (run_dir / "topas_field01.exit_code").unlink()
    for log in run_dir.glob("topas_field01*.log"):
        log.unlink()

    html = client.get(f"/studies/alpha/{run_id}/progress").get_json()["html"]

    assert "waiting…" in html and "initialising…" not in html


def test_progress_fragment_returns_the_live_block(client, tmp_path):
    run_id, _ = _completed_run(tmp_path)

    resp = client.get(f"/studies/alpha/{run_id}/progress")

    assert resp.status_code == 200
    body = resp.get_json()
    assert sorted(body) == ["html", "results_html", "status", "terminal"]
    assert body["status"] == "completed"
    assert "progress-meter" in body["html"]      # the bars are in the fragment
    assert "<html" not in body["html"]           # ...and only the fragment



def test_progress_shows_each_field_by_its_tps_name(client, tmp_path):
    """BEAM_NAME from the field's header, next to the file name, so a field can be recognised."""
    run_id, run_dir = _completed_run(tmp_path)
    field = run_dir / "topas_field01.txt"
    field.write_text("# BEAM_NAME: LAO 30 hip\n" + field.read_text())

    html = client.get(f"/studies/alpha/{run_id}/progress").get_json()["html"]

    assert "<code>topas_field01.txt</code> <span>LAO 30 hip</span>" in html


def test_progress_fragment_carries_results_finished_so_far(client, tmp_path):
    """Fields finish one at a time, and each writes its own CSVs.  The poll has to re-render
    the results table or a finished field stays invisible until the whole run ends -- which
    is what happened when the fragment carried only the progress bars.
    """
    run_id, run_dir = _completed_run(tmp_path)
    (run_dir / "topas_field01.exit_code").unlink()        # field done, run still going

    body = client.get(f"/studies/alpha/{run_id}/progress").get_json()

    assert body["status"] == "running" and body["terminal"] is False
    assert "scorer-table" in body["results_html"]         # the finished CSV is in there
    assert "BrainStem" in body["results_html"]
    # ...and the reader is told the table is not the whole plan yet.
    assert "still going" in body["results_html"]


def test_progress_fragment_reports_terminal_so_the_client_stops_polling(client, tmp_path):
    """A finished run gains a results table and buttons that live outside the fragment, so
    the page has to be loaded once more rather than polled forever."""
    run_id, run_dir = _completed_run(tmp_path)
    assert client.get(f"/studies/alpha/{run_id}/progress").get_json()["terminal"] is True

    (run_dir / "topas_field01.exit_code").unlink()        # back to running
    body = client.get(f"/studies/alpha/{run_id}/progress").get_json()
    assert body["status"] == "running" and body["terminal"] is False


def test_progress_fragment_for_an_unknown_run_is_404(client, tmp_path):
    assert client.get("/studies/alpha/run_20260101_000000/progress").status_code == 404


def test_task_page_polls_the_fragment_instead_of_reloading(client, tmp_path):
    run_id, run_dir = _completed_run(tmp_path)
    (run_dir / "topas_field01.exit_code").unlink()        # still running, so it auto-refreshes

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert f"/studies/alpha/{run_id}/progress" in body
    assert 'id="run-live"' in body
    assert "location.reload()" in body                    # only for the terminal hand-off
    assert "setTimeout(function () { location.reload(); }, 5000)" not in body


def test_pages_do_not_fetch_a_webfont_from_a_third_party(client, tmp_path):
    """Render-blocking on every load, and a request to Google on every view of a patient page."""
    run_id, _ = _completed_run(tmp_path)
    for path in ("/", "/studies", f"/studies/alpha/{run_id}"):
        body = client.get(path).data.decode()
        assert "fonts.googleapis.com" not in body
        assert "fonts.gstatic.com" not in body


def test_studies_fragment_returns_the_list_only(client, tmp_path):
    run_id, _ = _completed_run(tmp_path)

    resp = client.get("/studies/fragment")

    assert resp.status_code == 200
    body = resp.get_json()
    assert sorted(body) == ["active", "html"]
    assert "study-tile" in body["html"] and run_id in body["html"]
    assert "<html" not in body["html"]          # a fragment, not a page


def test_studies_fragment_active_flag_follows_the_queue(client, tmp_path):
    """`active` is what tells the client whether to keep polling."""
    run_id, run_dir = _completed_run(tmp_path)
    assert client.get("/studies/fragment").get_json()["active"] is False

    (run_dir / "topas_field01.exit_code").unlink()        # back to running
    assert client.get("/studies/fragment").get_json()["active"] is True


def test_studies_page_polls_the_fragment_instead_of_reloading(client, tmp_path):
    run_id, run_dir = _completed_run(tmp_path)
    (run_dir / "topas_field01.exit_code").unlink()        # running, so it auto-refreshes

    body = client.get("/studies").data.decode()

    assert "/studies/fragment" in body
    assert 'id="studies-list"' in body
    # The old behaviour, gone.  Matched on the call rather than the bare name, because the
    # replacement's comment explains what it replaced.
    assert "setTimeout(function () { location.reload(); }, 5000)" not in body
    assert "fetch(url" in body                           # polls instead


def test_studies_fragment_with_no_studies_is_still_valid(client, tmp_path):
    body = client.get("/studies/fragment").get_json()
    assert body["active"] is False
    assert "No studies yet" in body["html"]


# --- retired names must not leave the server, not even in the raw run files ---

def test_downloaded_scorer_csv_has_the_retired_names_corrected(client, tmp_path):
    """The run download ships the raw TOPAS CSVs alongside the report.  A reader who opens one
    must not find it naming a quantity PregDos does not report."""
    run_id, run_dir = _completed_run(tmp_path)
    name = _REAL_CSV.name
    on_disk = (run_dir / name).read_bytes()
    assert b"AmBDose_BrainStem" in on_disk and b"AmbientDoseEquivalent" in on_disk

    served = client.get(f"/studies/download/alpha/{run_id}/{name}").data

    assert b"AmBDose" not in served and b"AmbientDoseEquivalent" not in served
    assert b"DoseEquivNeutron_BrainStem" in served
    assert b"NeutronDoseEquivalent ( Sv )" in served
    # the data itself is untouched
    assert served.splitlines()[-1] == on_disk.splitlines()[-1]


def test_the_file_on_disk_is_left_exactly_as_topas_wrote_it(client, tmp_path):
    """Correcting the copy that leaves the server, not the record of what ran."""
    run_id, run_dir = _completed_run(tmp_path)
    before = (run_dir / _REAL_CSV.name).read_bytes()
    client.get(f"/studies/download/alpha/{run_id}/{_REAL_CSV.name}")
    assert (run_dir / _REAL_CSV.name).read_bytes() == before


def test_run_archive_corrects_the_names_too(client, tmp_path):
    run_id, _ = _completed_run(tmp_path)
    data = client.get(f"/studies/alpha/{run_id}/archive").data
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        served = zf.read(f"{run_id}/{_REAL_CSV.name}")
    assert b"AmBDose" not in served and b"DoseEquivNeutron_BrainStem" in served


def test_a_non_scorer_file_is_streamed_unchanged(client, tmp_path):
    """Only the scorer CSV header is rewritten; the TOPAS input is the reproducibility record
    and goes out byte for byte."""
    run_id, run_dir = _completed_run(tmp_path)
    served = client.get(f"/studies/download/alpha/{run_id}/topas_field01.txt").data
    assert served == (run_dir / "topas_field01.txt").read_bytes()


def test_pdf_dose_to_water_note_survives_the_physical_dose_annotation(monkeypatch):
    """The PDF is what clinicians read, and its RBE note branched on the annotated quantity
    string, so it never fired once Gy rows started saying "(physical dose)"."""
    from pregdos import report_pdf

    calls = []
    original = report_pdf.ReportPDF.bullet
    monkeypatch.setattr(report_pdf.ReportPDF, "bullet",
                        lambda self, text, *, markdown=False: (calls.append(text),
                                                               original(self, text, markdown=markdown))[1])
    groups = [{
        "scorer": "DoseWater_CTV", "display_scorer": "DoseWater", "structure": "CTV",
        "quantity": "DoseToWater", "display_quantity": "DoseToWater (physical dose)", "unit": "Gy",
        "rows": [{"field": 1, "field_name": "", "quantity": "DoseToWater", "unit": "Gy",
                  "sum": 1.0, "sd": 0.1, "problem": None, "simulated_histories": 1000}],
        "total_sum": 1.0, "total_sd": 0.1, "n_fields": 1,
    }]
    report_pdf.build_report_pdf(
        study="s", run_id="r", groups=groups, warnings=[], plan_fractions=30,
        generated_at="now", provenance={}, plan_uid=None,
    )
    assert any("proton RBE of 1.1" in t for t in calls)


def test_every_run_download_uses_the_same_name_scheme(client, tmp_path):
    """The ZIP used `study__run` while the reports used `study_run`, so the boundary between
    the study name and the run id was visible in one download and not the others."""
    run_id, _ = _completed_run(tmp_path)
    names = {
        path: client.get(f"/studies/alpha/{run_id}{path}").headers["Content-Disposition"]
        for path in ("/report.csv", "/report.pdf", "/archive")
    }
    assert names["/report.csv"] == f'attachment; filename="alpha__{run_id}_report.csv"'
    assert names["/report.pdf"] == f'attachment; filename="alpha__{run_id}_report.pdf"'
    assert names["/archive"] == f'attachment; filename="alpha__{run_id}.zip"'


# --- config file: dicomexport path and timeout, and --config ordering ---

def test_dicomexport_path_comes_from_config(write_config):
    from pregdos import webserver
    write_config('[paths]\ndicomexport = "/opt/bin/dicomexport"\n')
    assert webserver._dicomexport_cmd_prefix() == ["/opt/bin/dicomexport"]


def test_dicomexport_autodetect_is_unchanged_when_unconfigured(write_config):
    from pregdos import webserver
    write_config("[paths]\n")
    prefix = webserver._dicomexport_cmd_prefix()
    assert prefix[0].endswith("dicomexport") or prefix[1:] == ["-m", "dicomexport.main"]


def _conversion_params(run_dir):
    from pregdos.models import ConversionParameters

    return ConversionParameters(
        study_name="mystudy", run_dir=str(run_dir), dicom_rel="../dicom",
        beam_model_rel="../bm.csv", material_table_rel="../material.txt", output_basename="topas",
    )


def _spot_flags(mocker, tmp_path):
    from pregdos import webserver

    run = mocker.patch("pregdos.webserver.subprocess.run",
                       return_value=mocker.Mock(stdout="", stderr=""))
    (tmp_path / "topas_field01.txt").write_text("# topas")
    webserver.run_conversion(_conversion_params(tmp_path), [])
    cmd = run.call_args[0][0]
    return cmd[cmd.index("--spot-mode") + 1], cmd[cmd.index("--batches") + 1]


def test_dicomexport_is_asked_for_ten_batches_of_sources_by_default(mocker, tmp_path):
    """Both flags always explicit, so dicomexport's own defaults never apply."""
    assert _spot_flags(mocker, tmp_path) == ("sources", "10")


def test_single_batch_runs_one_batch(mocker, tmp_path):
    from pregdos import webserver

    run = mocker.patch("pregdos.webserver.subprocess.run",
                       return_value=mocker.Mock(stdout="", stderr=""))
    (tmp_path / "topas_field01.txt").write_text("# topas")
    params = _conversion_params(tmp_path)
    params.single_batch = True
    webserver.run_conversion(params, [])
    cmd = run.call_args[0][0]
    assert cmd[cmd.index("--batches") + 1] == "1"


def test_time_feature_mode_always_runs_one_batch(write_config, mocker, tmp_path):
    """dicomexport refuses more than one batch in time-feature mode."""
    write_config('[conversion]\nspot_mode = "timefeature"\n')
    assert _spot_flags(mocker, tmp_path) == ("timefeature", "1")


@pytest.mark.parametrize("requested, runs, warned", [
    (20000, 10, False),     # 3.03 per spot per batch: the lowest tested
    (19000, 10, True),
    (1000, 1, False),       # a single batch is not split, so nothing is rounded per batch
])
def test_too_few_primaries_for_the_batches_are_warned_about(tmp_path, requested, runs, warned):
    from pregdos import webserver

    (tmp_path / "topas_field01.txt").write_text(
        f"# REQUESTED_HISTORIES: {requested}\n# PARTICLE_SCALING: 1.0\n# SIMULATED_HISTORIES: {requested}\n"
        f"# SPOT_MODE: sources\n# SPOTS: 659\n# RUNS: {runs}\n# EVENTS_PER_RUN: 15\n")
    messages = webserver._batch_statistics_warnings(tmp_path, ["topas_field01.txt"])
    assert bool(messages) == warned
    if warned:
        assert "19,770" in messages[0] and "Single batch" in messages[0]


def test_overrides_follow_the_table_in_the_order_given(mocker, tmp_path):
    """materials.txt is pasted after the table -- the readers take the first pasted file as the
    table -- and the overrides keep their order, since TOPAS uses the first where they overlap."""
    from pregdos import webserver

    run = mocker.patch("pregdos.webserver.subprocess.run",
                       return_value=mocker.Mock(stdout="", stderr=""))
    (tmp_path / "topas_field01.txt").write_text("# topas")
    params = _conversion_params(tmp_path)
    params.material_overrides = [("Hip implant", "ImplantSteel"), ("BODY", "G4_WATER")]
    params.materials_file = "/cfg/materials.txt"
    webserver.run_conversion(params, [])

    cmd = run.call_args[0][0]
    includes = [cmd[i + 1] for i, a in enumerate(cmd) if a == "-S"]
    assert includes == ["../material.txt", "/cfg/materials.txt"]
    assert [cmd[i + 1] for i, a in enumerate(cmd) if a == "--material-override"] == [
        "Hip implant=ImplantSteel", "BODY=G4_WATER"]


def test_without_overrides_no_materials_are_pasted(mocker, tmp_path):
    from pregdos import webserver

    run = mocker.patch("pregdos.webserver.subprocess.run",
                       return_value=mocker.Mock(stdout="", stderr=""))
    (tmp_path / "topas_field01.txt").write_text("# topas")
    params = _conversion_params(tmp_path)
    params.materials_file = "/cfg/materials.txt"
    webserver.run_conversion(params, [])
    cmd = run.call_args[0][0]
    assert cmd.count("-S") == 1 and "--material-override" not in cmd


def _study_with_structures(tmp_path) -> dict[str, object]:
    """A /convert form for a study whose RTSTRUCT has CTV and "Hip implant".  Typed loosely:
    the override rows are lists."""
    form: dict[str, object] = dict(_convert_form(tmp_path))
    dicom_factory.flat_study(studies.dicom_path(tmp_path, "mystudy"), rois=("CTV", "Hip implant"))
    return form


def test_convert_passes_the_chosen_overrides(client, tmp_path, mocker):
    run = mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    form = _study_with_structures(tmp_path)
    form.update({"override_roi": ["Hip implant", ""], "override_material": ["Steel", ""]})

    client.post("/convert", data=form, follow_redirects=True)

    conversion = [c.args[0] for c in run.call_args_list if "--list-config" not in c.args[0]][-1]
    assert conversion[conversion.index("--material-override") + 1] == "Hip implant=Steel"


def test_an_unoffered_override_returns_to_the_setup_page_with_nothing_on_disk(client, tmp_path, mocker):
    mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    form = _study_with_structures(tmp_path)
    form.update({"override_roi": ["Femur"], "override_material": ["Steel"]})

    body = client.post("/convert", data=form, follow_redirects=True).data.decode()

    assert "&#39;Femur&#39; is not a structure of this study" in body
    assert 'name="override_roi"' in body                 # back on the setup page
    assert studies.list_runs(tmp_path, "mystudy") == []


def test_a_refused_override_keeps_the_choices_on_the_setup_page(client, tmp_path, mocker):
    """dicomexport refuses, e.g., a structure with a hole.  The user fixes one row, so the
    page comes back with the rows as submitted, not the upload page."""
    import subprocess

    def refuse(cmd, *args, **kwargs):
        if "--list-config" in cmd:
            return _fake_dicomexport(cmd, *args, **kwargs)
        raise subprocess.CalledProcessError(2, cmd, stderr=(
            "Using the defaults shipped with dicomexport (/x): ...\n"
            "--material-override 'Hip implant=Steel': 'Hip implant' has a hole\n"))

    mocker.patch("pregdos.webserver.subprocess.run", side_effect=refuse)
    form = _study_with_structures(tmp_path)
    form.update({"override_roi": ["Hip implant"], "override_material": ["Steel"]})

    body = client.post("/convert", data=form, follow_redirects=True).data.decode()

    assert "has a hole" in body
    assert "Using the defaults shipped" not in body
    assert '<option value="Hip implant" selected>' in body
    assert studies.list_runs(tmp_path, "mystudy") == []


def test_dicomexport_warnings_are_shown_after_a_successful_conversion(client, tmp_path, mocker):
    def warn(cmd, *args, **kwargs):
        result = _fake_dicomexport(cmd, *args, **kwargs)
        if "--list-config" not in cmd:
            result.stderr = ("Using the defaults shipped with dicomexport (/x): ...\n"
                             "Field 1: 35 of 659 spots round to 0 histories\n")
        return result

    mocker.patch("pregdos.webserver.subprocess.run", side_effect=warn)
    body = client.post("/convert", data=_convert_form(tmp_path), follow_redirects=True).data.decode()

    assert "dicomexport: Field 1: 35 of 659 spots round to 0 histories" in body
    assert "Using the defaults shipped" not in body


@pytest.mark.parametrize("line, shown", [
    # dicomexport 2.0's three statistics warnings, verbatim apart from the numbers.
    ("Field 1: rounding spot weights to whole histories per batch changes them by 1.6% of all primaries; "
     "99890 primaries are simulated for -N 100000. Increase -N or lower --batches.",
     "Field 1: rounding spot weights to whole histories per batch changes them by 1.6% of all primaries; "
     "99890 primaries are simulated for 100000 requested. Request more primaries or tick Single batch (no error bars)."),
    ("Field 1: 35 of 659 spots round to 0 histories at -N 1000 and are left out (14.9 of 1e+03 primaries). "
     "Increase -N to keep them.",
     "Field 1: 35 of 659 spots round to 0 histories at 1000 primaries and are left out (14.9 of 1e+03 primaries). "
     "Request more primaries to keep them."),
    ("Field 2: no spot gets a single history per batch at -N 10. Increase -N.",
     "Field 2: no spot gets a single history per batch at 10 primaries. Request more primaries."),
    # Anything else passes unchanged.
    ("Multiple DICOM RTDOSE files found, using the first one: RD.x.dcm",
     "Multiple DICOM RTDOSE files found, using the first one: RD.x.dcm"),
])
def test_dicomexport_warnings_speak_the_setup_page_s_terms(line, shown):
    """The user has a form, not dicomexport's -N and --batches."""
    from pregdos import webserver
    assert webserver._in_pregdos_terms(line) == shown


def test_scoring_with_overrides_says_up_front_what_is_approximate(client, tmp_path, mocker):
    """Not every structure is affected: only one an override lies inside.  The note says so
    before the run; the report names the structures once the masks exist (#153)."""
    mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    form = _study_with_structures(tmp_path)
    form.update({"score_neutron": "CTV",
                 "override_roi": ["Hip implant"], "override_material": ["Steel"]})

    body = client.post("/convert", data=form, follow_redirects=True).data.decode()

    assert "approximate where an override lies inside it" in body


def test_scoring_without_overrides_gets_no_note(client, tmp_path, mocker):
    mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    form = _study_with_structures(tmp_path)
    form.update({"score_neutron": "CTV"})

    body = client.post("/convert", data=form, follow_redirects=True).data.decode()

    assert "approximate where an override lies inside it" not in body


def _config_dir_passed(mocker, tmp_path):
    from pregdos import webserver

    run = mocker.patch("pregdos.webserver.subprocess.run",
                       return_value=mocker.Mock(stdout="", stderr=""))
    (tmp_path / "topas_field01.txt").write_text("# topas")
    webserver.run_conversion(_conversion_params(tmp_path), [])
    cmd = run.call_args[0][0]
    return cmd[cmd.index("--config-dir") + 1]


def test_dicomexport_is_given_the_configured_config_dir(write_config, mocker, tmp_path, monkeypatch):
    monkeypatch.delenv("PREGDOS_DICOMEXPORT_CONFIG_DIR", raising=False)
    write_config('[paths]\ndicomexport_config_dir = "/srv/site/dicomexport"\n')
    assert _config_dir_passed(mocker, tmp_path) == "/srv/site/dicomexport"


def test_the_environment_overrides_the_config_dir(write_config, mocker, tmp_path, monkeypatch):
    """How the container names a mounted directory: it ships no config file."""
    write_config('[paths]\ndicomexport_config_dir = "/srv/site/dicomexport"\n')
    monkeypatch.setenv("PREGDOS_DICOMEXPORT_CONFIG_DIR", "/etc/dicomexport")
    assert _config_dir_passed(mocker, tmp_path) == "/etc/dicomexport"


def test_without_a_site_config_dir_dicomexport_is_given_its_shipped_examples(
        write_config, mocker, tmp_path, monkeypatch):
    """Never nothing: dicomexport would then search ~/.config/dicomexport and /etc/dicomexport,
    which may belong to another installation on the host (#128)."""
    from dicomexport.config import DEFAULTS_DIR

    monkeypatch.delenv("PREGDOS_DICOMEXPORT_CONFIG_DIR", raising=False)
    write_config("")
    assert _config_dir_passed(mocker, tmp_path) == str(DEFAULTS_DIR)


def test_a_relative_config_dir_from_the_environment_is_a_flashable_error(
        write_config, mocker, tmp_path, monkeypatch):
    """The config file is validated at startup; the environment variable is not."""
    from pregdos import webserver

    write_config("")
    monkeypatch.setenv("PREGDOS_DICOMEXPORT_CONFIG_DIR", "dicomexport")
    run = mocker.patch("pregdos.webserver.subprocess.run")
    with pytest.raises(RuntimeError, match="not an absolute path"):
        webserver.run_conversion(_conversion_params(tmp_path), [])
    run.assert_not_called()


def test_dicomexport_timeout_reaches_subprocess(write_config, mocker, tmp_path):
    from pregdos import webserver

    write_config("[paths]\ndicomexport_timeout = 42\n")
    run = mocker.patch("pregdos.webserver.subprocess.run",
                       return_value=mocker.Mock(stdout="", stderr=""))
    (tmp_path / "topas_field01.txt").write_text("# topas")

    webserver.run_conversion(_conversion_params(tmp_path), [])
    assert run.call_args.kwargs["timeout"] == 42


def test_dicomexport_timeout_zero_means_wait_forever(write_config, mocker, tmp_path):
    from pregdos import webserver

    write_config("[paths]\ndicomexport_timeout = 0\n")
    run = mocker.patch("pregdos.webserver.subprocess.run",
                       return_value=mocker.Mock(stdout="", stderr=""))
    (tmp_path / "topas_field01.txt").write_text("# topas")

    webserver.run_conversion(_conversion_params(tmp_path), [])
    assert run.call_args.kwargs["timeout"] is None


def test_dicomexport_timeout_becomes_a_flashable_error(write_config, mocker, tmp_path):
    from pregdos import webserver

    write_config("[paths]\ndicomexport_timeout = 5\n")
    mocker.patch("pregdos.webserver.subprocess.run",
                 side_effect=webserver.subprocess.TimeoutExpired(cmd="dicomexport", timeout=5))

    with pytest.raises(RuntimeError, match="did not finish within 5 s"):
        webserver.run_conversion(_conversion_params(tmp_path), [])


def test_unrunnable_dicomexport_is_a_flashable_error_not_a_500(write_config, mocker, tmp_path):
    from pregdos import webserver

    write_config('[paths]\ndicomexport = "/nope/dicomexport"\n')
    mocker.patch("pregdos.webserver.subprocess.run",
                 side_effect=FileNotFoundError(2, "No such file or directory"))

    with pytest.raises(RuntimeError, match="Cannot run dicomexport"):
        webserver.run_conversion(_conversion_params(tmp_path), [])


def test_main_config_flag_is_applied_before_work_dir_is_read(tmp_path, monkeypatch, mocker):
    """--config is parsed after import, so main() must re-derive WORK_DIR from it."""
    from pregdos import webserver

    monkeypatch.delenv("PREGDOS_WORK_DIR", raising=False)
    path = tmp_path / "site.toml"
    path.write_text('[paths]\nwork_dir = "/srv/from-cli"\n')
    mocker.patch("pregdos.server.serve")
    try:
        webserver.main(["--config", str(path)])
        assert webserver.app.config["WORK_DIR"] == "/srv/from-cli"
    finally:
        webserver.config.set_config_path(None)
        webserver._apply_config()


def test_main_rejects_a_bad_config_before_binding_a_port(tmp_path, monkeypatch, mocker):
    from pregdos import webserver

    path = tmp_path / "bad.toml"
    path.write_text('[paths]\nwork_dr = "/typo"\n')
    run = mocker.patch("pregdos.server.serve")
    try:
        with pytest.raises(SystemExit) as exc:
            webserver.main(["--config", str(path)])
        assert exc.value.code == 2
        run.assert_not_called()
    finally:
        webserver.config.set_config_path(None)
        webserver._apply_config()


# ---------------------------------------------------------------------------
# The audit log must not claim something that did not happen
#
# With non-anonymized data the study name IS a patient name, so a premature record does not
# merely miscount -- it asserts in the journal that a patient's study was uploaded when the
# server refused it and deleted the directory again.
# ---------------------------------------------------------------------------

def _audit_actions(caplog):
    return [record.getMessage().split("action=")[1].split(" ")[0]
            for record in caplog.records if record.name == "pregdos.audit"]


def test_a_rejected_upload_is_not_recorded_as_an_upload(client, tmp_path, caplog):
    import logging

    data = {
        "beam_model": (io.BytesIO(b"col1,col2"), "beam.csv"),
        "material_table": (io.BytesIO(VALID_TABLE), "material.txt"),
        "study_dir": (io.BytesIO(b"data"), "study/CT.1.dcm"),
    }
    with caplog.at_level(logging.INFO, logger="pregdos.audit"):
        client.post("/upload", data=data, content_type="multipart/form-data",
                    follow_redirects=True)

    assert studies.list_studies(tmp_path) == [], "the study directory was left behind"
    actions = _audit_actions(caplog)
    assert "study.upload" not in actions, "a deleted study was recorded as uploaded"
    assert "study.upload.rejected" in actions, "the attempt should still leave a record"


def test_a_successful_upload_is_recorded_once_it_has_survived_validation(client, tmp_path, caplog):
    import logging

    source = tmp_path / "src"
    dicom_factory.flat_study(source)

    with caplog.at_level(logging.INFO, logger="pregdos.audit"):
        response = client.post("/upload", data=_upload_data(source),
                               content_type="multipart/form-data", follow_redirects=True)

    assert b"CTV" in response.data                      # the setup page rendered
    actions = _audit_actions(caplog)
    assert "study.upload" in actions
    assert "study.upload.rejected" not in actions


def test_an_upload_missing_a_modality_is_recorded_as_rejected(client, tmp_path, caplog):
    """The realistic rejection: a real DICOM study that is incomplete, not junk bytes."""
    import logging

    source = tmp_path / "src"
    dicom_factory.flat_study(source)
    for found in dicom_intake.scan(source).by_modality("RTDOSE"):
        found.path.unlink()

    with caplog.at_level(logging.INFO, logger="pregdos.audit"):
        client.post("/upload", data=_upload_data(source),
                    content_type="multipart/form-data", follow_redirects=True)

    assert studies.list_studies(tmp_path) == []
    assert _audit_actions(caplog) == ["study.upload.rejected"]


def test_a_failed_conversion_is_not_recorded_as_a_conversion(client, tmp_path, mocker, caplog):
    """Every failure below `create_run` deletes the run directory again, so an event emitted
    right after it named a run that no longer exists."""
    import logging

    _make_study(tmp_path, "alpha")
    mocker.patch("pregdos.webserver.run_conversion",
                 side_effect=RuntimeError("dicomexport fell over"))

    with caplog.at_level(logging.INFO, logger="pregdos.audit"):
        client.post("/convert", data={
            "study_name": "alpha", "beam_model_name": "beam.csv",
            "material_table_name": "material.txt", "nstat": "1000",
        }, follow_redirects=True)

    assert "run.convert" not in _audit_actions(caplog)


def test_a_successful_conversion_is_recorded(client, tmp_path, mocker, caplog):
    import logging

    _make_study(tmp_path, "alpha")
    mocker.patch("pregdos.webserver.run_conversion", return_value=ConversionResult(
        out_files=["topas_field01.txt"], study_name="alpha", run_id="run_0001",
        selected_structures=[],
    ))

    with caplog.at_level(logging.INFO, logger="pregdos.audit"):
        client.post("/convert", data={
            "study_name": "alpha", "beam_model_name": "beam.csv",
            "material_table_name": "material.txt", "nstat": "1000", "keep_infield": "on",
        }, follow_redirects=True)

    assert "run.convert" in _audit_actions(caplog)


def test_a_download_of_a_missing_file_is_not_recorded_as_a_download(client, tmp_path, caplog):
    """A 404 served no bytes. Recording it claims patient data left the server when it did not."""
    import logging

    _make_study(tmp_path, "alpha")
    run_id, _ = studies.create_run(tmp_path, "alpha")

    with caplog.at_level(logging.INFO, logger="pregdos.audit"):
        response = client.get(f"/studies/download/alpha/{run_id}/never_written.csv")

    assert response.status_code == 302, "a missing file redirects rather than serving"
    assert _audit_actions(caplog) == []


def test_a_download_that_serves_bytes_is_recorded(client, tmp_path, caplog):
    import logging

    _make_study(tmp_path, "alpha")
    run_id, run_dir = studies.create_run(tmp_path, "alpha")
    (run_dir / "topas.csv").write_text("# a header\n1,2,3\n")

    with caplog.at_level(logging.INFO, logger="pregdos.audit"):
        response = client.get(f"/studies/download/alpha/{run_id}/topas.csv")

    assert response.status_code == 200
    assert _audit_actions(caplog) == ["download.file"]


def test_a_deletion_that_left_the_study_on_disk_is_not_recorded_as_a_deletion(
        client, tmp_path, mocker, caplog):
    """`rmtree(ignore_errors=True)` can return with the directory still there. Claiming the
    patient data was deleted when it was not is the one lie an audit log must not tell."""
    import logging

    _make_study(tmp_path, "alpha")
    mocker.patch("pregdos.webserver.shutil.rmtree")      # silently does nothing, as rmtree can

    with caplog.at_level(logging.INFO, logger="pregdos.audit"):
        response = client.post("/studies/alpha/delete", follow_redirects=True)

    assert studies.list_studies(tmp_path) == ["alpha"], "the study is still on disk"
    assert _audit_actions(caplog) == ["study.delete.failed"]
    assert b"still on disk" in response.data, "the operator is told, not just the journal"


def test_a_deletion_that_succeeded_is_recorded(client, tmp_path, caplog):
    import logging

    _make_study(tmp_path, "alpha")

    with caplog.at_level(logging.INFO, logger="pregdos.audit"):
        client.post("/studies/alpha/delete", follow_redirects=True)

    assert studies.list_studies(tmp_path) == []
    assert _audit_actions(caplog) == ["study.delete"]


def test_a_rerun_is_recorded_only_once_the_outputs_are_actually_gone(
        client, tmp_path, mocker, caplog):
    """Clearing the outputs is the destructive half of a rerun and can fail on its own."""
    import logging

    _make_study(tmp_path, "alpha")
    run_id, run_dir = studies.create_run(tmp_path, "alpha")
    (run_dir / "topas_field01.txt").write_text("i:So/Example = 1")
    mocker.patch("pregdos.webserver._clear_run_outputs",
                 side_effect=OSError("read-only filesystem"))
    mocker.patch("pregdos.webserver.versions.submit_blocker", return_value=None)

    with caplog.at_level(logging.INFO, logger="pregdos.audit"):
        with pytest.raises(OSError):
            client.post(f"/studies/alpha/{run_id}/rerun")

    assert "run.rerun" not in _audit_actions(caplog)


def test_a_rerun_whose_submission_is_refused_says_so_in_the_journal(
        client, tmp_path, mocker, caplog):
    """`run.rerun` records only that the outputs are gone. Whether the work then started is a
    separate fact, and leaving it unrecorded made a refused submission look like a clean rerun."""
    import logging

    _make_study(tmp_path, "alpha")
    run_id, run_dir = studies.create_run(tmp_path, "alpha")
    (run_dir / "topas_field01.txt").write_text("i:So/Example = 1")
    mocker.patch("pregdos.webserver.versions.submit_blocker",
                 side_effect=[None, "TOPAS 4.0.1 is too old"])

    with caplog.at_level(logging.INFO, logger="pregdos.audit"):
        client.post(f"/studies/alpha/{run_id}/rerun", follow_redirects=True)

    actions = _audit_actions(caplog)
    assert actions == ["run.rerun", "run.submit.rejected"]
    assert "run.submit" not in actions, "nothing was submitted"


def test_a_submission_that_queued_nothing_is_not_recorded_as_a_submission(
        client, tmp_path, mocker, caplog):
    import logging

    _make_study(tmp_path, "alpha")
    run_id, run_dir = studies.create_run(tmp_path, "alpha")
    (run_dir / "topas_field01.txt").write_text("i:So/Example = 1")
    mocker.patch("pregdos.webserver.executor.submit_run", return_value=executor.RunInfo(
        backend="local", submitted="now", fields=[], errors=["sbatch: command not found"],
    ))

    with caplog.at_level(logging.INFO, logger="pregdos.audit"):
        client.post(f"/studies/alpha/{run_id}/rerun", follow_redirects=True)

    assert _audit_actions(caplog) == ["run.rerun", "run.submit.failed"]


# ---------------------------------------------------------------------------
# The WSGI entry point
#
# `pregdos-web` provisions the session key in main(); a WSGI server imports the module and
# never calls it.  On a FRESH deployment every worker would then pick its own random key, and
# a cookie signed by one worker is rejected by the next -- a login that works or does not
# depending on which worker answers, with nothing in the log to say why.
# ---------------------------------------------------------------------------

def _worker_key(state_dir, module):
    """The secret key a freshly-imported worker ends up with, in its own process."""
    import subprocess
    import sys
    import textwrap

    script = textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})
        import {module} as entry
        from pregdos.webserver import app
        print(app.secret_key)
    """)
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True,
        env={"STATE_DIRECTORY": str(state_dir), "PATH": os.environ.get("PATH", ""),
             "HOME": str(state_dir)},
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_two_wsgi_workers_agree_on_the_session_key(tmp_path):
    """The fix: pregdos.wsgi provisions before serving, and O_EXCL makes the second worker
    read what the first wrote rather than write its own."""
    first = _worker_key(tmp_path, "pregdos.wsgi")
    second = _worker_key(tmp_path, "pregdos.wsgi")

    assert first == second
    assert first == (tmp_path / "secret_key").read_text().strip()


def test_importing_the_app_directly_still_cannot_provision(tmp_path):
    """Documents why pregdos.wsgi exists: this is the path that breaks, and it is the one the
    systemd unit used to name."""
    first = _worker_key(tmp_path, "pregdos.webserver")
    second = _worker_key(tmp_path, "pregdos.webserver")

    assert first != second, "two workers agreeing here would mean the fixture proves nothing"
    assert not (tmp_path / "secret_key").exists()


def test_a_key_already_on_disk_is_shared_even_by_a_direct_import(tmp_path):
    """The narrow case Copilot identified: only a FRESH deployment diverges.  Once the file
    exists, every import reads it."""
    (tmp_path / "secret_key").write_text("a-key-written-earlier\n")
    (tmp_path / "secret_key").chmod(0o600)

    assert _worker_key(tmp_path, "pregdos.webserver") == "a-key-written-earlier"


def _worker_stderr(state_dir, module, body):
    """Run `body` in a fresh process that imported `module`, and return what it logged."""
    import subprocess
    import sys
    import textwrap

    script = textwrap.dedent(f"""
        import sys
        sys.path.insert(0, {str(Path(__file__).resolve().parent.parent)!r})
        import {module} as entry
    """) + textwrap.dedent(body)
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True,
        env={"STATE_DIRECTORY": str(state_dir), "PATH": os.environ.get("PATH", ""),
             "HOME": str(state_dir)},
    )
    assert result.returncode == 0, result.stderr
    return result.stderr


def test_the_wsgi_entry_point_configures_audit_logging(tmp_path):
    """Nothing else configures the root logger, so a WSGI deployment dropped every audit event
    silently -- on the deployment path the docs recommend, for the log that is the entire
    record of who saw which patient's study."""
    stderr = _worker_stderr(tmp_path, "pregdos.wsgi", """
        from pregdos import audit
        with entry.app.test_request_context('/'):
            audit.event("test.event", study="patient-x")
    """)

    assert "audit action=test.event" in stderr
    assert "study=patient-x" in stderr


def test_the_wsgi_entry_point_records_the_startup_facts(tmp_path):
    """`describe_policy` answers "who could sign in on the day of the incident"."""
    stderr = _worker_stderr(tmp_path, "pregdos.wsgi", "pass")

    assert "session key" in stderr
    assert "auth: disabled" in stderr


def test_importing_the_app_directly_leaves_audit_logging_off(tmp_path):
    """The counterpart: this is the path that silently drops events, and why wsgi.py exists."""
    stderr = _worker_stderr(tmp_path, "pregdos.webserver", """
        from pregdos import audit
        with entry.app.test_request_context('/'):
            audit.event("test.event", study="patient-x")
    """)

    assert "test.event" not in stderr


def test_a_rejection_does_not_copy_dicom_identifiers_into_the_journal(client, tmp_path, caplog):
    """dicom_intake names the actual PatientIDs when an upload mixes two patients, because
    that is useful to the person looking at the browser.  The journal has a different
    retention and a wider audience, so the audit line records the attempt, not the message."""
    import logging

    source = tmp_path / "src"
    dicom_factory.flat_study(source)
    dicom_factory.write(source / "CT.other.dcm", "CT", patient="SECRET-PATIENT-2")

    with caplog.at_level(logging.INFO, logger="pregdos.audit"):
        response = client.post("/upload", data=_upload_data(source),
                               content_type="multipart/form-data", follow_redirects=True)

    assert b"more than one patient" in response.data      # the user is still told plainly
    audit_lines = [r.getMessage() for r in caplog.records if r.name == "pregdos.audit"]
    assert audit_lines, "the attempt should still be recorded"
    assert not any("SECRET-PATIENT-2" in line for line in audit_lines)


# --- Eclipse's overrides prefill the setup page (#126) -------------------------------------------

_ECLIPSE = {"beekley": [("REL_ELEC_DENSITY", "0.001")], "HU_Steel": "S45C_Steel"}


def _fresh_setup_page(tmp_path, mocker) -> str:
    """The setup page as an upload renders it, for a study whose RTSTRUCT Eclipse overrode."""
    mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    _make_study(tmp_path)
    dicom_factory.flat_study(studies.dicom_path(tmp_path, "mystudy"),
                             rois=("BODY", "beekley", "CTV", "HU_Steel"), declared=_ECLIPSE)
    with app.test_request_context():
        return webserver._setup_page(tmp_path, "mystudy", "beam.csv", "material.txt")


def test_the_setup_page_starts_with_a_row_per_eclipse_override(tmp_path, mocker):
    body = _fresh_setup_page(tmp_path, mocker)

    assert '<option value="beekley" selected>' in body
    assert '<option value="HU_Steel" selected>' in body
    assert '<option value="CTV" selected>' not in body
    assert "Eclipse: REL_ELEC_DENSITY=0.001" in body
    assert "Eclipse: MaterialID=S45C_Steel" in body
    # Nothing preselected without a site mapping: each row starts at "No override".
    assert " selected>ImplantSteel<" not in body and " selected>Steel<" not in body
    assert body.count("No override (CT conversion)") == 3          # two Eclipse rows + a spare


def test_the_site_mapping_preselects_eclipse_materials(tmp_path, mocker, write_config):
    write_config('[overrides]\neclipse_materials = { S45C_Steel = "G4_STAINLESS-STEEL" }\n')

    body = _fresh_setup_page(tmp_path, mocker)

    # A Geant4 material is not in the dropdown, so it comes as "Other" with its name typed in.
    assert 'value="G4_STAINLESS-STEEL"' in body
    assert f'<option value="{overrides.OTHER}" selected>' in body
    assert "MaterialID=S45C_Steel, preselected by the site" in body


def test_no_override_rows_are_skipped_and_other_passes_the_typed_material(client, tmp_path, mocker):
    run = mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    form = _study_with_structures(tmp_path)
    form.update({"override_roi": ["Hip implant", "CTV", ""],
                 "override_material": [overrides.OTHER, "", ""],
                 "override_material_other": ["G4_BONE_COMPACT_ICRU", "", ""]})

    client.post("/convert", data=form, follow_redirects=True)

    conversion = [c.args[0] for c in run.call_args_list if "--list-config" not in c.args[0]][-1]
    assert [conversion[i + 1] for i, a in enumerate(conversion) if a == "--material-override"] == [
        "Hip implant=G4_BONE_COMPACT_ICRU"]


def test_a_refusal_brings_a_typed_geant4_material_back_in_its_field(client, tmp_path, mocker):
    mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    form = _study_with_structures(tmp_path)
    form.update({"override_roi": ["Hip implant", "Femur"],
                 "override_material": [overrides.OTHER, "Steel"],
                 "override_material_other": ["G4_BONE_COMPACT_ICRU", ""]})

    body = client.post("/convert", data=form, follow_redirects=True).data.decode()

    assert "&#39;Femur&#39; is not a structure of this study" in body
    assert 'value="G4_BONE_COMPACT_ICRU"' in body
    assert studies.list_runs(tmp_path, "mystudy") == []


def test_the_results_page_shows_no_total_for_a_field_without_results(client, tmp_path):
    """Codex review of #132: a total over the fields that happen to have results looks
    complete.  The page says which field has none instead."""
    from tests.test_reporting import _finished_sources_run
    _make_study(tmp_path, "alpha")
    run_id, run_dir = studies.create_run(tmp_path, "alpha")
    _finished_sources_run(run_dir, short=3)

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert "No total: no result for field 3" in body
    assert "All 2 fields" not in body


def test_a_refusal_keeps_the_ticked_scorers(client, tmp_path, mocker):
    """Codex review of #132: the page came back with every scorer box cleared, so fixing the
    override and resubmitting gave a run without out-of-field scoring."""
    import re
    mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    form = _study_with_structures(tmp_path)
    form.update({"score_neutron": ["CTV"], "score_gamma": ["Hip implant"],
                 "override_roi": ["Femur"], "override_material": ["Steel"]})

    body = client.post("/convert", data=form, follow_redirects=True).data.decode()

    assert "&#39;Femur&#39; is not a structure of this study" in body
    ticked = set(re.findall(r'name="score_(\w+)" value="([^"]+)"\s*checked', body))
    assert ticked == {("neutron", "CTV"), ("gamma", "Hip implant")}


@pytest.mark.parametrize("basename", ["rtdose", "RTDOSE", "RtDose"])
def test_the_basename_rtdose_is_reserved_for_the_export(client, tmp_path, mocker, basename):
    """Its field cubes would be rtdose_field<nn>.dcm, which the RTDOSE export writes over --
    in any case, on a case-insensitive file system."""
    mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    form = _study_with_structures(tmp_path)
    form.update({"output_basename": basename})

    body = client.post("/convert", data=form, follow_redirects=True).data.decode()

    assert "reserved for the RTDOSE export" in body
    assert studies.list_runs(tmp_path, "mystudy") == []


# --- LET (#155) ---

@pytest.mark.parametrize("dlet, tlet, flags", [
    (False, False, []),
    (True, False, ["--dlet"]),
    (False, True, ["--tlet"]),
    (True, True, ["--dlet", "--tlet"]),
])
def test_dicomexport_is_asked_for_the_let_that_was_ticked(mocker, tmp_path, dlet, tlet, flags):
    from pregdos import webserver

    run = mocker.patch("pregdos.webserver.subprocess.run",
                       return_value=mocker.Mock(stdout="", stderr=""))
    (tmp_path / "topas_field01.txt").write_text("# topas")
    params = _conversion_params(tmp_path)
    params.dlet, params.tlet = dlet, tlet
    webserver.run_conversion(params, [])
    cmd = run.call_args[0][0]

    assert [arg for arg in cmd if arg in ("--dlet", "--tlet")] == flags
    assert cmd[-2:] == ["../dicom", "topas"]          # the positional arguments stay last


@pytest.mark.parametrize("ticked", [{"score_dlet": "1"}, {"score_tlet": "1"}])
def test_let_without_the_in_field_dose_is_refused(client, tmp_path, mocker, ticked):
    """The LET scorers sit in the in-field block that unticking the dose removes, and the plan
    dLET is weighted by the fields' dose cubes."""
    run = mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    form = _study_with_structures(tmp_path)
    form.pop("keep_infield", None)
    form.update({"score_neutron": "CTV", **ticked})     # a structure, so something is scored

    body = client.post("/convert", data=form, follow_redirects=True).data.decode()

    assert "LET needs the in-field dose scorer" in body
    assert studies.list_runs(tmp_path, "mystudy") == []
    assert not [c for c in run.call_args_list if "--list-config" not in c[0][0]]
    # The refused choice is shown, not quietly reset.
    name = next(iter(ticked))
    assert f'name="{name}" value="1" checked' in body


def test_let_with_the_in_field_dose_is_passed_to_dicomexport(client, tmp_path, mocker):
    run = mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    form = _convert_form(tmp_path, {"score_dlet": "1", "score_tlet": "1"})

    resp = client.post("/convert", data=form, follow_redirects=True)

    assert resp.status_code == 200
    assert len(studies.list_runs(tmp_path, "mystudy")) == 1
    (cmd,) = [c[0][0] for c in run.call_args_list if "--list-config" not in c[0][0]]
    assert "--dlet" in cmd and "--tlet" in cmd


def test_the_setup_page_offers_let_with_its_mask_threshold(client, tmp_path, write_config):
    write_config("[export]\nlet_dose_threshold = 0.05\n")
    _make_study(tmp_path)
    from pregdos import webserver
    with webserver.app.test_request_context():
        body = webserver._setup_page(tmp_path, "mystudy", "beam.csv", "material.txt")

    assert 'name="score_dlet" value="1" >' in body
    assert 'name="score_tlet" value="1" >' in body
    assert "below\n        5 % of its maximum" in body
    # Offered only while the in-field dose is ticked: the script disables the fieldset holding
    # them, and a disabled fieldset's checkboxes are not submitted.
    fieldset = body[body.index('<fieldset class="form-row dependent-options" id="let-options">'):]
    assert fieldset.index('name="score_dlet"') < fieldset.index("</fieldset>")
    assert fieldset.index('name="score_tlet"') < fieldset.index("</fieldset>")
    assert "options.disabled = !dose.checked" in body


@pytest.mark.parametrize("basename", ["rtdose_dlet", "RTDOSE_x"])
def test_every_basename_starting_rtdose_is_reserved(client, tmp_path, mocker, basename):
    """The LET exports are rtdose_dlet_field<nn>.dcm, the dose cubes of the basename rtdose_dlet."""
    mocker.patch("pregdos.webserver.subprocess.run", side_effect=_fake_dicomexport)
    form = _study_with_structures(tmp_path)
    form.update({"output_basename": basename})

    body = client.post("/convert", data=form, follow_redirects=True).data.decode()

    assert "reserved for the RTDOSE export" in body
    assert studies.list_runs(tmp_path, "mystudy") == []


def test_the_results_page_says_the_export_holds_let_in_kev_per_um(client, tmp_path):
    run_id, run_dir = _dose_only_run(tmp_path)
    topas_input = run_dir / _REAL_TOPAS.name
    topas_input.write_text(topas_input.read_text() + '\ns:Sc/LETd/Quantity = "ProtonLET"\n')
    (run_dir / f"{topas_input.stem}_LETd.dcm").write_bytes(b"cube")

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert "It also holds dLET as plans of their own: the fields' dLET as one plan, and the plan dLET." in body
    assert "LET plans hold keV/µm, although Eclipse shows them as Gy" in body
    assert "the <code>README.txt</code> lists their limitations" in body
    # Beside the download, not only in the README: the fields plan invites Eclipse's sum (#163).
    assert "Eclipse may add up the fields' LET and show the sum as the plan's total" in body
    assert "For the whole plan, use the plan dLET." in body


def test_the_results_page_of_a_run_without_let_does_not_mention_it(client, tmp_path):
    run_id, _ = _dose_only_run(tmp_path)

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert "keV/µm" not in body


def test_a_run_short_a_let_cube_says_so_instead_of_offering_the_export(client, tmp_path):
    run_id, run_dir = _dose_only_run(tmp_path)
    topas_input = run_dir / _REAL_TOPAS.name
    topas_input.write_text(topas_input.read_text() + '\ns:Sc/LETd/Quantity = "ProtonLET"\n')

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert "The dose export is unavailable for this run" in body
    assert "dLET for field(s) 1" in body
    assert f"/studies/alpha/{run_id}/rtdose" not in body


# --- Codex review of PR #139 (#166) ---

def test_submit_refuses_a_run_that_was_submitted_already(client, tmp_path, mocker):
    """Submitted again, a finished run kept its outputs, and TOPAS wrote each batch a second
    time beside the first.  Rerun is the way, as it clears them."""
    run_id, run_dir = _dose_only_run(tmp_path)
    run = mocker.patch("pregdos.executor.subprocess.run")
    popen = mocker.patch("pregdos.executor.subprocess.Popen")

    resp = client.post("/submit", data={"study_name": "alpha", "run_id": run_id,
                                        "out_files": "topas_field01.txt"}, follow_redirects=True)

    assert b"it has been submitted already. Use Rerun" in resp.data
    run.assert_not_called()
    popen.assert_not_called()


def test_a_failed_export_does_not_serve_the_bundle_already_there(client, tmp_path):
    """The rebuild failed, and the old bundle under the final name went out with HTTP 200."""
    run_id, run_dir = _dose_only_run(tmp_path)
    bundle = run_dir / rtdose.bundle_name(run_dir)
    bundle.write_bytes(b"PK old or damaged bundle")
    (run_dir / "topas_field02.txt").write_text("second field, no cube\n")

    resp = client.get(f"/studies/alpha/{run_id}/rtdose")

    assert resp.status_code == 302
    assert not bundle.exists()


# --- The SLURM partition, chosen at submission (#146) ---

_SINFO = "debug*|up|28|64000|1-00:00:00\nlong|up|64|512000|7-00:00:00\nbroken|down|8|16000|2:00:00\n"


def _slurm(monkeypatch, mocker, sinfo=_SINFO):
    """The SLURM backend, with `sinfo` listing ``sinfo`` (None: sinfo cannot be read)."""
    from pregdos import partitions
    monkeypatch.setenv("PREGDOS_EXECUTOR", "slurm")
    mocker.patch("pregdos.webserver.partitions.list_partitions",
                 return_value=None if sinfo is None else partitions.parse_sinfo(sinfo))
    mocker.patch("pregdos.webserver.versions.submit_blocker", return_value=None)


def _submitted(mocker, backend=executor.SLURM):
    return mocker.patch("pregdos.webserver.executor.submit_run", return_value=executor.RunInfo(
        backend=backend, submitted="now", fields=[executor.FieldJob("topas_field01.txt", "7")]))


def test_the_local_backend_shows_no_partition(client, tmp_path):
    run_id, _ = _converted_run(tmp_path)

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert "Submit run" in body
    assert 'name="partition"' not in body and "Partition" not in body


def test_slurm_offers_its_partitions_by_name_with_its_default_preselected(client, tmp_path, monkeypatch, mocker):
    """#172: SLURM's default is the partition shown first, by its name, not an option of its own."""
    _slurm(monkeypatch, mocker)
    run_id, _ = _converted_run(tmp_path)

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert '<option value="debug" selected>debug — 28 CPUs, ' in body
    assert 'value=""' not in body and "SLURM default" not in body
    assert '<option value="long">long — 64 CPUs, 500 GB, max 7-00:00:00</option>' in body
    assert '<option value="broken" disabled>broken — 8 CPUs, 16 GB, max 2:00:00, down</option>' in body


def test_the_configured_partition_is_preselected(client, tmp_path, monkeypatch, mocker, write_config):
    write_config('[scheduler]\npartition = "long"\n')
    _slurm(monkeypatch, mocker)
    run_id, _ = _converted_run(tmp_path)

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert '<option value="long" selected>' in body


def test_without_sinfo_the_page_says_where_the_run_goes(client, tmp_path, monkeypatch, mocker):
    _slurm(monkeypatch, mocker, sinfo=None)
    run_id, _ = _converted_run(tmp_path)

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert 'name="partition"' not in body
    assert "Partition: SLURM default (the partition list could not be read)." in body


def test_the_chosen_partition_is_submitted(client, tmp_path, monkeypatch, mocker):
    _slurm(monkeypatch, mocker)
    run_id, run_dir = _converted_run(tmp_path)
    submit = _submitted(mocker)

    client.post(f"/studies/alpha/{run_id}/submit", data={"partition": "long"})

    submit.assert_called_once_with(run_dir, ["topas_field01.txt", "topas_field02.txt"], "long")


@pytest.mark.parametrize("partition, reason", [
    ("research", "is not one this site offers"),
    ("broken", "is down"),
])
def test_a_partition_that_cannot_be_used_is_refused(client, tmp_path, monkeypatch, mocker, partition, reason):
    """The list is read again at submission: a form can be posted by hand."""
    _slurm(monkeypatch, mocker)
    run_id, _ = _converted_run(tmp_path)
    submit = _submitted(mocker)

    resp = client.post(f"/studies/alpha/{run_id}/submit", data={"partition": partition}, follow_redirects=True)

    assert f"Cannot submit: partition &#39;{partition}&#39; {reason}" in resp.data.decode()
    submit.assert_not_called()


def test_rerun_preselects_the_partition_the_run_went_to(client, tmp_path, monkeypatch, mocker):
    _slurm(monkeypatch, mocker)
    run_id, run_dir = _completed_run(tmp_path)
    info = json.loads((run_dir / "run.json").read_text())
    (run_dir / "run.json").write_text(json.dumps({**info, "backend": "slurm", "partition": "long"}))

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert "Rerun" in body
    assert '<option value="long" selected>' in body


def test_rerun_of_a_run_sent_to_slurms_default_preselects_it_by_name(client, tmp_path, monkeypatch, mocker,
                                                                     write_config):
    """Runs submitted before #172 recorded "" for SLURM's default; the rerun names it."""
    write_config('[scheduler]\npartition = "long"\n')
    _slurm(monkeypatch, mocker)
    run_id, run_dir = _completed_run(tmp_path)
    info = json.loads((run_dir / "run.json").read_text())
    (run_dir / "run.json").write_text(json.dumps({**info, "backend": "slurm", "partition": ""}))

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert '<option value="long" selected>' in body      # the site's choice comes before SLURM's


def test_rerun_can_go_to_another_partition(client, tmp_path, monkeypatch, mocker):
    _slurm(monkeypatch, mocker)
    run_id, run_dir = _completed_run(tmp_path)
    submit = _submitted(mocker)

    client.post(f"/studies/alpha/{run_id}/rerun", data={"partition": ""})

    submit.assert_called_once_with(run_dir, ["topas_field01.txt"], "")


def test_a_refused_partition_leaves_the_results_of_a_rerun_alone(client, tmp_path, monkeypatch, mocker):
    _slurm(monkeypatch, mocker)
    run_id, run_dir = _completed_run(tmp_path)
    submit = _submitted(mocker)

    resp = client.post(f"/studies/alpha/{run_id}/rerun", data={"partition": "broken"}, follow_redirects=True)

    assert "Cannot rerun: partition &#39;broken&#39; is down" in resp.data.decode()
    submit.assert_not_called()
    assert (run_dir / "topas_field01.exit_code").exists()
    assert (run_dir / _REAL_CSV.name).exists()


def test_nothing_usable_on_offer_refuses_a_rerun_that_posts_no_partition(
        client, tmp_path, monkeypatch, mocker, write_config):
    """The allowlist names no partition sinfo lists: no dropdown, so no field is posted."""
    write_config('[scheduler]\npartitions = ["clinical"]\n')
    _slurm(monkeypatch, mocker, sinfo="research*|up|16|32000|infinite\n")
    run_id, run_dir = _completed_run(tmp_path)
    submit = _submitted(mocker)

    body = client.get(f"/studies/alpha/{run_id}").data.decode()
    resp = client.post(f"/studies/alpha/{run_id}/rerun", follow_redirects=True)

    assert 'name="partition"' not in body and "could not be read" not in body
    assert "No partition this site offers is available" in body
    assert "Cannot rerun: SLURM&#39;s default partition is not one this site offers" in resp.data.decode()
    submit.assert_not_called()
    assert (run_dir / "topas_field01.exit_code").exists()


def test_a_down_default_is_not_offered_and_a_rerun_to_it_is_refused(client, tmp_path, monkeypatch, mocker):
    _slurm(monkeypatch, mocker, sinfo="clinical*|down|64|131072|7-00:00:00\nlong|up|64|512000|7-00:00:00\n")
    run_id, run_dir = _completed_run(tmp_path)
    submit = _submitted(mocker)

    body = client.get(f"/studies/alpha/{run_id}").data.decode()
    resp = client.post(f"/studies/alpha/{run_id}/rerun", data={"partition": ""}, follow_redirects=True)

    assert "SLURM default" not in body
    assert '<option value="long" selected>' in body
    assert "Cannot rerun: SLURM&#39;s default partition &#39;clinical&#39; is down" in resp.data.decode()
    submit.assert_not_called()
    assert (run_dir / "topas_field01.exit_code").exists()


@pytest.mark.parametrize("backend, partition, shown", [
    ("slurm", "clinical", "SLURM, partition clinical"),
    ("slurm", "", "SLURM, default partition"),
    ("slurm", None, "SLURM"),               # submitted before the partition was recorded
    ("local", None, "local"),
])
def test_the_run_page_says_where_the_run_executed_as_the_reports_do(client, tmp_path, backend, partition, shown):
    """#172: the page and its live updates, worded as the reports' "Executed on"."""
    run_id, run_dir = _completed_run(tmp_path)
    meta = json.loads((run_dir / "run.json").read_text())
    meta["backend"] = backend
    if partition is not None:
        meta["partition"] = partition
    (run_dir / "run.json").write_text(json.dumps(meta))

    page = client.get(f"/studies/alpha/{run_id}").data.decode()
    fragment = client.get(f"/studies/alpha/{run_id}/progress").get_json()["html"]

    for html in (page, fragment):
        assert f"<strong>Backend:</strong> {shown}\n" in html


def test_the_progress_fragment_carries_the_notes_of_a_run_started_since_the_page_loaded(client, tmp_path):
    """A queued local run gets its notes when it starts: the polled block has to show them (#175)."""
    run_id, run_dir = _completed_run(tmp_path)
    meta = json.loads((run_dir / "run.json").read_text())
    meta["notes"] = ["topas_field01.txt runs on 3 threads instead of 12, to fit the memory"]
    (run_dir / "run.json").write_text(json.dumps(meta))

    html = client.get(f"/studies/alpha/{run_id}/progress").get_json()["html"]

    assert "runs on 3 threads instead of 12, to fit the memory" in html


def test_run_detail_lists_the_files_as_they_are_after_the_metrics(client, tmp_path, monkeypatch):
    """Computing the metrics the first time replaces TOPAS's .bin masks with .npz ones (#175):
    the page links to the files that exist once it has, not to the ones it deleted."""
    run_id, run_dir = _completed_run(tmp_path)
    (run_dir / "structure_mask_CTV.bin").write_bytes(b"\0" * 8)
    render = webserver._render_results

    def compacting(run_dir, *args):
        (run_dir / "structure_mask_CTV.bin").unlink()
        (run_dir / "structure_mask_CTV.npz").write_bytes(b"npz")
        return render(run_dir, *args)

    monkeypatch.setattr(webserver, "_render_results", compacting)

    body = client.get(f"/studies/alpha/{run_id}").data.decode()

    assert "structure_mask_CTV.npz" in body
    assert "structure_mask_CTV.bin" not in body
