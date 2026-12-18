"""Context pack rules, path guard and contract comparison."""

import copy

import pytest
from epic_kit import HANG, ORDER, approve_epic, files
from hapm_epic import contracts, pack
from hapm_epic.model import EpicSettings

ROUTE = "shop-stock:POST /stock/{sku}/reservations"


def test_pack_is_small_valid_and_only_points_at_code(settings: EpicSettings) -> None:
    epic, _, _ = approve_epic(settings, "SHOP-1", ORDER)
    assert len(epic.context_packs) == 3
    for given in epic.context_packs.values():
        assert pack.validate_pack(given) == [] and pack.size(given) <= 8 * 1024
        assert "def " not in str(given) and "import " not in str(given)  # no code in a pack


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"extra": 1}, "extra"),
        ({"targets": []}, "targets"),
        ({"allowed_paths": ["**"]}, "allowed_paths"),
        ({"allowed_paths": ["../other/**"]}, "allowed_paths"),
        ({"task_id": "OTHER-1-T1"}, "task_id"),
        ({"risk_tier": "none"}, "risk_tier"),
        ({"open_questions": ["x" * 9000]}, "8 KB"),
    ],
)
def test_bad_packs_are_rejected(settings: EpicSettings, change: dict[str, object], reason: str) -> None:
    epic, _, _ = approve_epic(settings, "SHOP-1", HANG)
    assert reason in " ".join(pack.validate_pack({**epic.context_packs["SHOP-1-T1"], **change}))


def test_a_changed_pack_is_not_the_approved_one(settings: EpicSettings) -> None:
    epic, _, _ = approve_epic(settings, "SHOP-1", HANG)
    given = copy.deepcopy(epic.context_packs["SHOP-1-T1"])
    assert pack.published(epic, given) is None
    given["allowed_paths"].append("infra/main.tf")
    assert "not the pack" in str(pack.published(epic, given))
    epic.approvals = [a for a in epic.approvals if a["what"] != "plan"]
    assert "no recorded approval" in str(pack.published(epic, epic.context_packs["SHOP-1-T1"]))


@pytest.mark.parametrize(
    ("path", "ok"),
    [
        ("stock/api.py", True),
        ("stock/deep/x.py", True),
        ("tests/test_a.py", True),
        ("tests/deep/test_a.py", False),
        ("stockroom/api.py", False),
        ("stock/../secrets/a.py", False),
        ("/stock/api.py", False),
        ("stock\\api.py", False),
        ("C:/stock/api.py", False),
        ("", False),
    ],
)
def test_path_guard(path: str, ok: bool) -> None:
    assert pack.path_allowed(path, ["stock/**", "tests/*.py"]) is ok


def change(repo: str, path: str, old: str, new: str, protected: list[str]) -> contracts.Report:
    before = files(repo)
    assert old in before[path]
    return contracts.compare(repo, "a" * 40, before, {**before, path: before[path].replace(old, new)}, protected)


def test_route_contract() -> None:
    api = "stock/api.py"
    gone = change("shop-stock", api, '"/stock/{sku}/reservations"', '"/stock/{sku}/holds"', [ROUTE])
    assert f"{ROUTE} is gone" in gone.breaking and gone.blocked(may_change=False) and not gone.blocked(may_change=True)
    field = change("shop-stock", api, '{"status": "reserved"}', '{"state": "reserved"}', [ROUTE])
    assert field.breaking == [f"{ROUTE} loses field status"]
    more = change("shop-stock", api, '{"status": "reserved"}', '{"status": "reserved", "id": "1"}', [ROUTE])
    assert not more.breaking and more.compatible == [f"{ROUTE} gains field id"] and more.blocked(may_change=False)
    required = change("shop-stock", api, "quantity: int)", "quantity: int, owner: str)", [ROUTE])
    assert required.breaking == [f"{ROUTE} gains the required param owner"]
    inside = change("shop-stock", "stock/store.py", "not enough stock", "too little stock", [ROUTE])
    assert not (inside.breaking or inside.compatible or inside.unverified) and ROUTE in inside.checked


def test_message_library_and_table_contracts() -> None:
    sent = change("shop-orders", "orders/service.py", '"sku": sku, "quantity"', '"quantity"', ["topic:orders.created"])
    assert "topic:orders.created loses field sku" in sent.breaking
    lib = change("shop-common", "shop_common/money.py", "def to_cents(amount", "def cents(amount", ["lib:shop-common"])
    assert any("loses function" in b for b in lib.breaking)
    kind = change("shop-common", "shop_common/money.py", "-> int", "-> str", ["lib:shop-common"])
    assert any("from int to str" in b for b in kind.breaking)
    before = files("shop-stock")
    after = {**before, "db/1.sql": "ALTER TABLE stock DROP COLUMN quantity;"}
    ddl = contracts.compare("shop-stock", "a" * 40, before, after, [])
    assert ddl.breaking and ddl.blocked(may_change=False)


def test_csharp_contract() -> None:
    controller = (
        '[ApiController]\n[Route("payments")]\npublic class PayController : ControllerBase\n{\n'
        "    [HttpPost]\n    public IActionResult Pay(PayRequest request)\n    {\n        return Ok();\n    }\n}\n"
    )
    before = {
        "Api/Api.csproj": '<Project Sdk="Microsoft.NET.Sdk.Web"></Project>',
        "Api/PayController.cs": controller,
        "Api/PayRequest.cs": "public record PayRequest(string OrderId, int Cents);\n",
    }
    after = {**before, "Api/PayRequest.cs": "public record PayRequest(string OrderId);\n"}
    old, _ = contracts.surfaces("pay", "a" * 40, before, False)
    assert list(old) == ["pay:POST /payments"]
    report = contracts.compare("pay", "a" * 40, before, after, list(old))
    assert report.breaking == ["pay:POST /payments loses param request.Cents"]
