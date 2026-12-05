"""Pipeline Monitor's Create / Edit pipeline form, offline: the SQL it builds, credential masking and the confirm gate.

Nothing reaches a cluster: server_impl's create / alter / test functions are replaced by fakes."""

from __future__ import annotations

from typing import Any

import pytest

import singlestore_mcp.server_impl as server_impl
from singlestore_mcp.apps import pipeline_monitor as pm

SECRET = "s3cr3t-Key/xyz"


def _spec(**over: Any) -> dict[str, Any]:
    spec = {"name": "p1", "database": "d", "source": "S3", "location": "bucket/x/", "config": '{"region":"us-east-1"}',
            "credentials": {"aws_access_key_id": "AKIATEST", "aws_secret_access_key": SECRET}, "table": "t",
            "format": "CSV", "fields_terminated_by": ",", "fields_enclosed_by": '"', "lines_terminated_by": "\n",
            "ignore_lines": 1, "errors": "skip_all"}
    spec.update(over)
    return spec


def test_create_csv_masks_credentials() -> None:
    shown = " ".join(pm.build_create(_spec()).split())
    real = pm.build_create(_spec(), masked=False)
    assert shown.startswith("CREATE PIPELINE `p1` AS LOAD DATA S3 'bucket/x/'")
    assert "CONFIG '{\"region\": \"us-east-1\"}'" in shown
    assert SECRET not in shown and "AKIATEST" not in shown and pm.MASK in shown
    assert SECRET in real and "AKIATEST" in real
    assert "SKIP ALL ERRORS" in shown and "INTO TABLE `t`" in shown and "IGNORE 1 LINES" in shown
    # the clause order the docs give: source, CONFIG, CREDENTIALS, error handling, INTO TABLE, format
    order = [shown.index(x) for x in ("LOAD DATA S3", "CONFIG", "CREDENTIALS", "SKIP ALL ERRORS", "INTO TABLE", "FIELDS TERMINATED BY")]
    assert order == sorted(order)


def test_create_json_and_avro_mappings() -> None:
    js = pm.build_create(_spec(format="JSON", mapping="a <- a\nb <- x::y DEFAULT 0"))
    assert "FORMAT JSON" in js and "`a` <- a" in js and "`b` <- x::y DEFAULT 0" in js
    av = pm.build_create(_spec(format="AVRO", avro_registry="reg:8081", mapping="a <- %::a"))
    assert "FORMAT AVRO SCHEMA REGISTRY 'reg:8081'" in av and "`a` <- %::a" in av


def test_create_rejects_bad_input() -> None:
    with pytest.raises(ValueError):
        pm.build_create(_spec(source="FTP"))
    with pytest.raises(ValueError):
        pm.build_create(_spec(name=""))
    with pytest.raises(ValueError):
        pm.build_create(_spec(config="{not json"))


def test_alter_one_statement_per_change() -> None:
    stmts = pm.build_alter({"name": "p1", "changes": {"batch_interval": 100, "credentials": {"k": "v123"}, "out_of_order": False}})
    assert len(stmts) == 3 and all(s.startswith("ALTER PIPELINE `p1`") for s in stmts)
    assert any("SET BATCH_INTERVAL 100" in s for s in stmts)
    assert any("DISABLE OUT_OF_ORDER OPTIMIZATION" in s for s in stmts)
    assert not any("v123" in s for s in stmts)
    assert any("v123" in s for s in pm.build_alter({"name": "p1", "changes": {"credentials": {"k": "v123"}}}, masked=False))


def test_mask_text() -> None:
    assert SECRET not in pm.mask_text(f"error near '{SECRET}'", _spec())


def test_preview_runs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_impl, "create_pipeline", lambda *a, **k: pytest.fail("preview must not run anything"))
    r = pm.pipeline_form_preview(_spec()).structured_content
    assert r["statements"] and SECRET not in r["sql"]


def test_apply_needs_confirm_and_masks(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[tuple[str, Any]] = []
    monkeypatch.setattr(server_impl, "create_pipeline", lambda sql, database=None: ran.append((sql, database)) or {})
    monkeypatch.setattr(server_impl, "test_pipeline",
                        lambda name, database=None, limit=10: {"columns": ["a"], "rows": [[1]] * 20})
    with pytest.raises(ValueError, match="confirmed"):
        pm.pipeline_form_apply(_spec())
    assert not ran
    r = pm.pipeline_form_apply(_spec(), confirm=True, test=True).structured_content
    assert len(ran) == 1 and ran[0][0].startswith(pm.FORM_MARKER) and SECRET in ran[0][0] and ran[0][1] == "d"
    assert SECRET not in str(r) and r["test"]["rows"] == [[1]] * 10


def test_apply_error_is_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(sql: str, database: str | None = None) -> None:
        raise RuntimeError(f"bad credentials {SECRET}")

    monkeypatch.setattr(server_impl, "create_pipeline", boom)
    with pytest.raises(ValueError) as err:
        pm.pipeline_form_apply(_spec(), confirm=True)
    assert SECRET not in str(err.value)


def test_marker_comment_passes_the_create_and_alter_checks() -> None:
    assert server_impl._CREATE_PIPELINE_RE.match(f"{pm.FORM_MARKER} CREATE PIPELINE p AS LOAD DATA S3 'b' INTO TABLE t")
    assert server_impl._ALTER_PIPELINE_RE.match(f"{pm.FORM_MARKER} ALTER PIPELINE p SET BATCH_INTERVAL 10")
