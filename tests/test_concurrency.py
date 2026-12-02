"""Concurrency tests verifying AC-04 competing approvals and single-use transitions."""

from __future__ import annotations

import threading
from contextlib import closing
from pathlib import Path

from emergency_assistance.db import connect, reset_database
from emergency_assistance.models import (
    ApproveAssistanceRequestOutput,
    InsufficientFundsError,
    InvalidStateTransitionError,
    RecordPaymentOutput,
)
from emergency_assistance.service import EmergencyAssistanceService


def test_ac04_competing_approvals_by_two_managers_cannot_overspend(tmp_path: Path) -> None:
    """Two managers approve two $600 requests against a $1,000 fund simultaneously."""
    db_path = tmp_path / "concurrency.db"
    reset_database(db_path)

    with closing(connect(db_path)) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"

    setup_svc = EmergencyAssistanceService(db_path)
    req1 = setup_svc.create_assistance_request(
        participant_id="part-cb-1",
        fund_id="fund-cb-utilities",
        purpose="Winter heating bill",
        amount_usd="600.00",
        staff_id="staff-cb-cw-1",
    ).request
    req2 = setup_svc.create_assistance_request(
        participant_id="part-cb-2",
        fund_id="fund-cb-utilities",
        purpose="Transit & electric relief",
        amount_usd="600.00",
        staff_id="staff-cb-cw-1",
    ).request

    barrier = threading.Barrier(2)
    successes: list[ApproveAssistanceRequestOutput] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker(request_id: str, manager_id: str) -> None:
        # Each thread instantiates its own service & SQLite connection
        thread_svc = EmergencyAssistanceService(db_path)
        barrier.wait(timeout=5.0)
        try:
            result = thread_svc.approve_assistance_request(
                request_id=request_id,
                decision_note=f"Approved by {manager_id}",
                staff_id=manager_id,
            )
        except Exception as exc:
            with lock:
                errors.append(exc)
        else:
            with lock:
                successes.append(result)

    t1 = threading.Thread(target=worker, args=(req1.id, "staff-cb-pm-1"))
    t2 = threading.Thread(target=worker, args=(req2.id, "staff-cb-pm-2"))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert len(successes) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], InsufficientFundsError)

    fund = setup_svc.get_funding_summary(
        fund_id="fund-cb-utilities", staff_id="staff-cb-pm-1"
    ).funds[0]
    assert fund.allocated_cents == 100_000
    assert fund.committed_cents == 60_000
    assert fund.paid_cents == 0
    assert fund.available_cents == 40_000
    assert fund.available_usd == "400.00"

    r1 = setup_svc.get_assistance_request(request_id=req1.id, staff_id="staff-cb-pm-1").request
    r2 = setup_svc.get_assistance_request(request_id=req2.id, staff_id="staff-cb-pm-1").request
    assert sorted([r1.status, r2.status]) == ["Approved", "Pending"]


def test_five_way_competing_approvals_strictly_respect_fund_cap(tmp_path: Path) -> None:
    """Five simultaneous $300 approvals against a $1,000 fund allow exactly three."""
    db_path = tmp_path / "five_way.db"
    reset_database(db_path)

    setup_svc = EmergencyAssistanceService(db_path)
    request_ids = [
        setup_svc.create_assistance_request(
            participant_id="part-cb-1" if idx % 2 == 0 else "part-cb-2",
            fund_id="fund-cb-utilities",
            purpose=f"Utility aid batch #{idx}",
            amount_usd="300.00",
            staff_id="staff-cb-cw-1",
        ).request.id
        for idx in range(5)
    ]

    barrier = threading.Barrier(len(request_ids))
    successes: list[ApproveAssistanceRequestOutput] = []
    errors: list[Exception] = []
    lock = threading.Lock()

    def worker(request_id: str, manager_id: str) -> None:
        thread_svc = EmergencyAssistanceService(db_path)
        barrier.wait(timeout=5.0)
        try:
            result = thread_svc.approve_assistance_request(
                request_id=request_id,
                staff_id=manager_id,
            )
        except Exception as exc:
            with lock:
                errors.append(exc)
        else:
            with lock:
                successes.append(result)

    threads = [
        threading.Thread(
            target=worker,
            args=(req_id, "staff-cb-pm-1" if idx % 2 == 0 else "staff-cb-pm-2"),
        )
        for idx, req_id in enumerate(request_ids)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert len(successes) == 3
    assert len(errors) == 2
    assert all(isinstance(err, InsufficientFundsError) for err in errors)

    fund = setup_svc.get_funding_summary(
        fund_id="fund-cb-utilities", staff_id="staff-cb-pm-1"
    ).funds[0]
    assert fund.committed_cents == 90_000
    assert fund.available_cents == 10_000

    all_requests = setup_svc.list_assistance_requests(
        fund_id="fund-cb-utilities", staff_id="staff-cb-pm-1"
    ).requests
    statuses = [r.status for r in all_requests]
    assert statuses.count("Approved") == 3
    assert statuses.count("Pending") == 2


def test_competing_approval_and_payment_on_same_request_succeed_once(tmp_path: Path) -> None:
    """Simultaneous approvals or payments for the exact same request cannot double-count."""
    db_path = tmp_path / "same_request.db"
    reset_database(db_path)

    setup_svc = EmergencyAssistanceService(db_path)
    req = setup_svc.create_assistance_request(
        participant_id="part-cb-1",
        fund_id="fund-cb-utilities",
        purpose="Water bill",
        amount_usd="300.00",
        staff_id="staff-cb-cw-1",
    ).request

    # Two managers race to approve the exact same request
    approve_barrier = threading.Barrier(2)
    approve_ok: list[ApproveAssistanceRequestOutput] = []
    approve_err: list[Exception] = []
    lock = threading.Lock()

    def approve_worker(manager_id: str) -> None:
        thread_svc = EmergencyAssistanceService(db_path)
        approve_barrier.wait(timeout=5.0)
        try:
            res = thread_svc.approve_assistance_request(request_id=req.id, staff_id=manager_id)
        except Exception as exc:
            with lock:
                approve_err.append(exc)
        else:
            with lock:
                approve_ok.append(res)

    t1 = threading.Thread(target=approve_worker, args=("staff-cb-pm-1",))
    t2 = threading.Thread(target=approve_worker, args=("staff-cb-pm-2",))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert len(approve_ok) == 1
    assert len(approve_err) == 1
    assert isinstance(approve_err[0], InvalidStateTransitionError)

    fund_after_approve = setup_svc.get_funding_summary(
        fund_id="fund-cb-utilities", staff_id="staff-cb-fin-1"
    ).funds[0]
    assert fund_after_approve.committed_cents == 30_000
    assert fund_after_approve.available_cents == 70_000

    # Two finance calls race to pay the exact same Approved request
    pay_barrier = threading.Barrier(2)
    pay_ok: list[RecordPaymentOutput] = []
    pay_err: list[Exception] = []

    def pay_worker() -> None:
        thread_svc = EmergencyAssistanceService(db_path)
        pay_barrier.wait(timeout=5.0)
        try:
            res = thread_svc.record_payment(request_id=req.id, staff_id="staff-cb-fin-1")
        except Exception as exc:
            with lock:
                pay_err.append(exc)
        else:
            with lock:
                pay_ok.append(res)

    p1 = threading.Thread(target=pay_worker)
    p2 = threading.Thread(target=pay_worker)
    p1.start()
    p2.start()
    p1.join(timeout=10.0)
    p2.join(timeout=10.0)

    assert len(pay_ok) == 1
    assert len(pay_err) == 1
    assert isinstance(pay_err[0], InvalidStateTransitionError)

    fund_after_pay = setup_svc.get_funding_summary(
        fund_id="fund-cb-utilities", staff_id="staff-cb-fin-1"
    ).funds[0]
    assert fund_after_pay.committed_cents == 0
    assert fund_after_pay.paid_cents == 30_000
    assert fund_after_pay.available_cents == 70_000
