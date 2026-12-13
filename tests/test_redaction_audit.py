import json
import sqlite3
import subprocess
import sys


def test_redaction_audit_passes_clean_text_file(tmp_path):
    from hydra_aci.audit.redaction import audit_redaction

    canary = "HYDRA_CANARY_SECRET_clean"
    path = tmp_path / "trace.jsonl"
    path.write_text('{"authorization":"[REDACTED]","status":"ok"}\n', encoding="utf-8")

    report = audit_redaction([path], canary=canary)

    assert report["ok"] is True
    assert report["issues"] == []
    assert report["scanned_files"] == 1
    assert canary not in json.dumps(report)


def test_redaction_audit_reports_text_file_leak_without_echoing_canary(tmp_path):
    from hydra_aci.audit.redaction import audit_redaction

    canary = "HYDRA_CANARY_SECRET_text"
    path = tmp_path / "capabilities.json"
    path.write_text(json.dumps({"capabilities": [{"token": canary}]}), encoding="utf-8")

    report = audit_redaction([path], canary=canary)
    raw_report = json.dumps(report, sort_keys=True)

    assert report["ok"] is False
    assert len(report["issues"]) == 1
    assert report["issues"][0]["kind"] == "file"
    assert report["issues"][0]["path"] == str(path)
    assert report["issues"][0]["line"] == 1
    assert canary not in raw_report


def test_redaction_audit_recurses_directories_for_text_artifacts(tmp_path):
    from hydra_aci.audit.redaction import audit_redaction

    canary = "HYDRA_CANARY_SECRET_nested"
    nested = tmp_path / "logs" / "session"
    nested.mkdir(parents=True)
    (nested / "events.jsonl").write_text(f'{{"message":"{canary}"}}\n', encoding="utf-8")

    report = audit_redaction([tmp_path], canary=canary)

    assert report["ok"] is False
    assert report["scanned_files"] == 1
    assert report["issues"][0]["path"].endswith("events.jsonl")


def test_redaction_audit_reports_sqlite_archive_leak_without_echoing_canary(tmp_path):
    from hydra_aci.audit.redaction import audit_redaction

    canary = "HYDRA_CANARY_SECRET_sqlite"
    db_path = tmp_path / "hydra_archive.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "CREATE TABLE execution_traces (id INTEGER PRIMARY KEY, action_sequence_json TEXT)"
        )
        conn.execute(
            "INSERT INTO execution_traces (action_sequence_json) VALUES (?)",
            (json.dumps([{"cookie": canary}]),),
        )
        conn.commit()
    finally:
        conn.close()

    report = audit_redaction([], canary=canary, archive_dbs=[db_path])
    raw_report = json.dumps(report, sort_keys=True)

    assert report["ok"] is False
    assert report["scanned_databases"] == 1
    assert report["issues"][0]["kind"] == "sqlite"
    assert report["issues"][0]["table"] == "execution_traces"
    assert report["issues"][0]["column"] == "action_sequence_json"
    assert report["issues"][0]["rowid"] == 1
    assert canary not in raw_report


def test_redaction_audit_cli_exits_nonzero_for_leak_without_echoing_canary(tmp_path):
    canary = "HYDRA_CANARY_SECRET_cli"
    path = tmp_path / "hydra_aci.log"
    path.write_text(f"credential leaked: {canary}\n", encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "hydra_aci.audit.redaction",
            "--canary",
            canary,
            "--json",
            str(path),
        ],
        cwd=".",
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 1
    assert canary not in result.stdout
    assert canary not in result.stderr
    report = json.loads(result.stdout)
    assert report["ok"] is False
    assert report["issues"][0]["path"] == str(path)


def test_redaction_audit_cli_exits_zero_for_clean_artifacts(tmp_path):
    canary = "HYDRA_CANARY_SECRET_clean_cli"
    path = tmp_path / "hydra_aci.log"
    path.write_text("credential=[REDACTED]\n", encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "hydra_aci.audit.redaction",
            "--canary",
            canary,
            "--json",
            str(path),
        ],
        cwd=".",
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0
    report = json.loads(result.stdout)
    assert report["ok"] is True
    assert report["issues"] == []
    assert canary not in result.stdout
