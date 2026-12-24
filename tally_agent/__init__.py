"""Year-end Tally automation: bank statements, loan schedules and demat/broker ledgers -> Tally XML."""
from .bank import process_bank, unused_emi_warnings
from .core import Result, Voucher
from .demat import DematConfig, process_demat
from .export import build_outputs
from .loans import read_schedule, schedule_vouchers

__all__ = ["process_bank", "unused_emi_warnings", "Result", "Voucher", "DematConfig", "process_demat",
           "build_outputs", "read_schedule", "schedule_vouchers"]
