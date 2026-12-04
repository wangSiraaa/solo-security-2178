"""Command line entry: run a local demonstration or start the web UI."""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

from .scenario import build_full_correction_demo, happy_path, incident_setup
from .insurance import ClaimOffice
from .insurance.scenario import run_three_slot_drill
from .insurance.service import COMMON_GUARANTEE_FIRST, RESPONSIBLE_DEPOSIT_FIRST
from .service import CouponError, CouponService
from .store import Store


def _print_json(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False))


def run_demo(db_path: str, *, reset: bool = True) -> int:
    if db_path != ":memory:" and reset and Path(db_path).exists():
        Path(db_path).unlink()
    store = Store(db_path)
    service = CouponService(store=store)
    try:
        if reset and db_path != ":memory:":
            service.reset_data()
        result = build_full_correction_demo(service)
        state = service.get_state()

        print("=" * 78)
        print("福利社制券/库房/兑换本地演练")
        print("=" * 78)
        print("\n[1] 干净路径：独立来源 + 封条 + 柜台签收 + 顾客兑换")
        hp = result["happy_path"]
        print(f"  来料批次: {hp['material_lot_id']}")
        print(f"  独立来源: {hp['source_id']} / 段 {hp['segment_id']}")
        print(f"  封包/封条: {hp['stack_id']} / SEAL-HAPPY")
        print(f"  柜台回执: {hp['receipt_id']}")
        print(f"  兑换结果: {hp['redemption']['redemption_id']} - {hp['redemption']['message']}")
        print("  演示暗码（只在印制清单显示一次）:")
        for item in hp["print_manifest_once"]:
            print(f"    {item['ticket_no']}: {item['secret']}")

        inc = result["incident"]
        print("\n[2] 甲乙两机恢复同一备份")
        print("  甲机实名预订叠 STACK-A-RESERVED：印到一半、旧交接回执未全")
        print("  旧柜复核封条与甲机专属连续见证后，原批次可证")
        print("  后续旧交接单齐全 -> 已领取券补正持有事实，未领取券补齐交割")
        print(f"  A-RES-001 先兑现: {inc['a1_redemption']['redemption_id']}")

        print("\n[3] 后续发现乙机已从同一旧段印过 B-EVT-101..103")
        holds = inc["finding"].get("corrections", {})
        print(f"  已兑现、不得重发: {holds.get('redeemed_no_reissue', [])}")
        print(f"  已领取、冻结核查: {holds.get('claimed_frozen', [])}")
        print(f"  未领取、立即隔离: {holds.get('unclaimed_isolated', [])}")
        print("  不同公开票号不产生第二个独立兑奖权；暗码/哈希不进入公开状态。")

        print("\n[4] 恢复独立来源并更正柜台回执")
        print(f"  新来源: {inc['new_source_id']}")
        print(f"  回执 {inc['a_receipt_id']} 已改为 STACK-B-NEW")
        print("  STACK-A-RESERVED 仍可查验，但不再是 COUNTER-2 当前回执所领走的叠")
        print(f"  新叠兑换: {inc['n1_redemption']['redemption_id']}")

        print("\n[5] 服务当前决定")
        d = state["decision"]
        print(f"  优先事项: {d['priority']}")
        print(f"  第一站: {d['first_stop']}")
        print(f"  可交割叠: {', '.join(d['sendable_stack_ids']) or '(无)'}")
        print(f"  建议: {d['recommendation']}")
        print("\n本地网页入口: python run.py serve --db data/demo.db")
        print(f"数据已持久化: {db_path}")
        return 0
    finally:
        service.close()


def run_office_demo(
    db_path: str,
    *,
    settlement_service: str,
    reset: bool = True,
    pre_delivery_loss: bool = False,
) -> int:
    """Run the coupon incident plus the three-slot claim-office drill."""
    if db_path != ":memory:" and reset and Path(db_path).exists():
        Path(db_path).unlink()
    store = Store(db_path)
    service = CouponService(store=store)
    try:
        build_full_correction_demo(service)
        office = ClaimOffice(service.conn, coupon_service=service)
        if reset:
            office.reset_office()

        receipt = service.conn.execute(
            "SELECT receipt_id, received_at FROM counter_receipts "
            "WHERE original_stack_id='STACK-A-RESERVED' ORDER BY rowid LIMIT 1"
        ).fetchone()
        received_at = datetime.fromisoformat(receipt["received_at"])
        if pre_delivery_loss:
            # Acceptance variant: place the loss strictly before the delivery
            # / counter receipt so the corrected chain re-adjudicates it.
            loss_at = (received_at - timedelta(hours=3)).isoformat(timespec="seconds")
        else:
            loss_at = (received_at + timedelta(hours=6)).isoformat(timespec="seconds")
        deadline = (received_at + timedelta(days=1, hours=2)).isoformat(timespec="seconds")

        result = run_three_slot_drill(
            office,
            settlement_service=settlement_service,
            receipt_id=receipt["receipt_id"],
            loss_occurred_at=loss_at,
            morning_deadline=deadline,
            selection_reason="CLI 演练选定该结算服务；每张划款凭据可回溯选择证据",
        )

        def balances(report: dict) -> str:
            return ", ".join(
                f"{a['account_id']}={a['balance']}" for a in report["accounts"]
            )

        print("=" * 78)
        print("承保账房事故赔付三格演练")
        print("=" * 78)
        print(f"选定结算服务: {settlement_service}")
        print(f"  {result['setup']['settlement_service']['settlement_service_name']}")
        print(f"损失时点: {loss_at}（交割前变体={pre_delivery_loss}）")
        for slot_no in (2, 3):
            report = result[f"slot{slot_no}"]
            print(f"\n[第 {slot_no} 格] 账户余额: {balances(report)}")
            for d in report["disbursements"]:
                ev = d["decision_evidence"]
                print(
                    f"  划款 {d['payment_ref']}: {d['amount']} 元 "
                    f"<- {d['funding_kind']}（规则 {ev.get('rule')}）"
                )
            for v in report["procurement_vouchers"]:
                print(f"  采购凭证 {v['voucher_id']}: {v['state']}")
            for o in report["unpaid_obligations"]:
                print(f"  仍待落实: {o['kind']} {o['amount']} 元（{o['status']}）")
            for c in report["claims"]:
                snap = report["claim_statuses_at_slot"][c["claim_id"]]
                print(f"  索赔 {c['claim_ref']}: 本格状态={snap}")
        print("\n账房状态与全部凭据可用 GET /api/office/state 查看（无暗码/指纹）。")
        print(f"数据已持久化: {db_path}")
        return 0
    finally:
        service.close()


def run_serve(db_path: str, host: str, port: int) -> int:
    from .web import create_server

    service = CouponService(db_path)
    httpd = create_server(service, host=host, port=port)
    print(f"Coupon demo listening on http://{host}:{port}")
    print("Press Ctrl+C to stop.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopping...")
    finally:
        httpd.server_close()
        service.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="coupon-demo")
    sub = parser.add_subparsers(dest="command")

    demo = sub.add_parser("demo", help="run terminal demonstration")
    demo.add_argument("--db", default="data/demo.db")
    demo.add_argument("--no-reset", action="store_true")

    serve = sub.add_parser("serve", help="start local web UI/API")
    serve.add_argument("--db", default="data/demo.db")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)

    office = sub.add_parser("office", help="run the claim-office three-slot drill")
    office.add_argument("--db", default="data/office.db")
    office.add_argument(
        "--service",
        choices=[COMMON_GUARANTEE_FIRST, RESPONSIBLE_DEPOSIT_FIRST],
        default=COMMON_GUARANTEE_FIRST,
        help="选择并只交付一种结算服务",
    )
    office.add_argument(
        "--pre-delivery-loss",
        action="store_true",
        help="验收变体：把损失时点放到交割/柜台签收之前重判责任",
    )
    office.add_argument("--no-reset", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "demo":
        return run_demo(args.db, reset=not args.no_reset)
    if args.command == "office":
        return run_office_demo(
            args.db,
            settlement_service=args.service,
            reset=not args.no_reset,
            pre_delivery_loss=args.pre_delivery_loss,
        )
    if args.command == "serve":
        return run_serve(args.db, args.host, args.port)

    # Default local entry point starts the web UI on 127.0.0.1:8000.
    return run_serve("data/demo.db", "127.0.0.1", 8000)


if __name__ == "__main__":
    raise SystemExit(main())
