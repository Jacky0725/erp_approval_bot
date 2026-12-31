from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from rule_engine import ANILINE_RULE, RuleEngine
from workbuddy_recovery_20261217 import checked_row, correct, release_timeout, TIMEOUT


@pytest.fixture(scope="module")
def engine():
    return RuleEngine.from_structured_excel(ROOT / "config/rules_structured.xlsx")


@pytest.mark.parametrize("name", [
    "2-氯-6-硝基苯胺", "2-硝基苯胺盐酸盐(2-Nitroanilinehydrochloride)", "2-(甲硫基)苯胺(2-氨基茴香硫醚)",
    "4-苄氧基苯胺", "2-碘-5-(三氟甲基)苯胺", "4-(2-氨基乙基)苯胺", "3'-氨基苯甲酰苯胺",
    "4,4′-二甲基二苯胺", "对甲苯胺盐酸盐(p-Toluidinehydrochloride)", "4-溴-N-甲基苯胺",
    "2-碘-5-甲基苯胺", "aniline", "p-toluidine", "邻茴香胺"])
def test_aniline(engine, name):
    decision = engine.classify({"reagent_name": name, "ordinary_evidence_complete": False})
    assert decision["final_category"] == "高毒类"
    assert ANILINE_RULE in decision["matched_rule_ids"]
    assert not decision["need_manual_review"]


@pytest.mark.parametrize("name", ["苯胺空瓶", "聚苯胺", "苯胺溶液", "不含苯胺", "乙醇(苯胺)", "苄胺",
                                  "N-乙酰苯胺", "polyaniline", "无标签疑似苯胺", "苯胺/乙醇", "苯胺试纸"])
def test_exclusions(engine, name):
    assert ANILINE_RULE not in engine.classify({"reagent_name": name}).get("matched_rule_ids", [])


def identity():
    return {"试剂清单号": "SJ1", "_erp_record_id": "1", "试剂名称": "4-苄氧基苯胺",
            "CAS号": "", "序号": "1", "type": "", "desc": ""}


def test_guards():
    original = identity()
    row = dict(original, _erp_parent_state="wait")
    for rows in ([], [row, row], [dict(row, CAS号="1")], [dict(row, _erp_parent_state="yes")]):
        with pytest.raises(ValueError):
            checked_row(rows, original)


def test_correction_readback_and_no_retry(tmp_path, engine):
    entry = ("batch", identity(), "普通类")
    row = dict(identity(), _erp_parent_state="wait", 物化特性="普通类")
    client, bridge = Mock(), Mock()
    client.fetch_reagent_detail.return_value = [row]
    client._odoo_property_identity.return_value = (25, "普通类")
    client.save_physicochemical_property_by_id.return_value = SimpleNamespace(saved=True, verified=True)
    with pytest.raises(RuntimeError, match="回读"):
        correct(bridge, client, engine, entry, tmp_path)
    with pytest.raises(FileExistsError):
        correct(bridge, client, engine, entry, tmp_path)
    client.save_physicochemical_property_by_id.assert_called_once()
    row["物化特性"] = "高毒类"
    assert correct(bridge, client, engine, entry, tmp_path) == "already_correct"


def test_timeout_only_when_blank(tmp_path):
    state = dict(status="protocol_isolated", dispatch_state="rejected", response_failure={"code":"timeout"})
    bridge, client = Mock(), Mock()
    bridge.batch_path.return_value = tmp_path
    row = dict(identity(), _erp_parent_state="wait", 物化特性="普通类")
    client.fetch_reagent_detail.return_value = [row]
    pending = [(TIMEOUT, identity(), None)]
    with pytest.raises(ValueError):
        release_timeout(bridge, client, pending, state)
    bridge.save.assert_not_called()
    row["物化特性"] = "-"
    release_timeout(bridge, client, pending, state)
    assert state["status"] == "superseded_failed"
    client.save_physicochemical_property_by_id.assert_not_called()


@pytest.mark.parametrize("changed", [{"cas_code":"11-11-1"}, {"name":"4-苄氧基苯胺溶液"},
                                     {"phchproperty_id":[9,"易爆类"]}, {"sequence":2}])
def test_last_read_blocks_changes(changed):
    from erp_api_client import ErpApiClient
    client = ErpApiClient(None, {})
    client.write_enabled = lambda: True
    client._odoo_property_id = lambda category: 9
    line = dict(id=1, sequence=1, name=identity()["试剂名称"], cas_code=False,
                phchproperty_id=[25,"普通类"], reagent_list_id=[3,"SJ1"])
    client._read_odoo_line_record = lambda rid: {**line, **changed}
    client._rpc_call = Mock()
    expected = dict(identity(), _expected_property_id=25, _expected_property="普通类")
    result = client._save_odoo_property("1", "高毒类", expected, {"_erp_parent_id":"3"}, allow_canary=False)
    assert not result.saved
    client._rpc_call.assert_not_called()


def test_correct_verified_and_skipped(tmp_path, engine):
    before = dict(identity(), _erp_parent_state="wait", 物化特性="普通类")
    after = dict(before, 物化特性="高毒类")
    entry = ("batch", identity(), "普通类")
    bridge, client = Mock(), Mock()
    client._odoo_property_identity.return_value = (25, "普通类")
    client.fetch_reagent_detail.side_effect = [[before], [after], [after]]
    client.save_physicochemical_property_by_id.return_value = SimpleNamespace(saved=True, verified=True)
    assert correct(bridge, client, engine, entry, tmp_path) == "verified"
    assert correct(bridge, client, engine, entry, tmp_path) == "already_correct"
    client.save_physicochemical_property_by_id.assert_called_once()


def test_input_only_preserves_identity_checks(engine):
    import json
    from workbuddy_decision import classify
    record = identity()
    raw = {"status":"input_only", "reason":"仅按原名", "source_url":"", "searched":False,
           "verification_basis":"model_knowledge", "verified_name":"", "verified_cas":""}
    row = {"物化特性类别":"普通类", "判断依据":"身份核验：" + json.dumps(raw, ensure_ascii=False)}
    result, _ = classify(engine, {"input":record, "key":"1"}, row, [], {})
    assert result["物化特性类别"] == "高毒类"
    assert "input_only" in result["判断依据"]
    record["CAS号"] = "64-17-5"
    result, _ = classify(engine, {"input":record, "key":"1"}, row, [], {})
    assert result["物化特性类别"] != "高毒类"
