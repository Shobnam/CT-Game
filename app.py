from __future__ import annotations

import hashlib
import html as _html
import io
import json
from datetime import datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

import pandas as pd
import plotly.express as px
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
import streamlit as st

EXPECTED_25_COLUMNS: List[str] = [
    "patient_id", "identifier", "patient_name", "engagement_status", "language_preference",
    "source", "panel_booking_status", "reporting_date", "ct_appointment_id", "ct_session_name",
    "scheduled_datetime", "physiotherapy_session", "physiotherapist_reference", "all_phone_numbers",
    "ai_attempts_for_ct_session", "ai_picked_for_ct_session", "manual_attempts_per_ct",
    "final_action", "final_action_reason", "cancellation_criteria_status",
    "cancellation_criteria_reason", "ai_selected_slot_date", "ai_call_date",
    "ai_call_summary", "ai_selected_date_display",
]

DEFAULT_CALLERS: List[Dict[str, Any]] = [
    {"caller": "Anmol", "primary": "MARATHI", "secondary_1": "HINDI", "tertiary": "ENGLISH", "quaternary": "NONE", "availability": "Full Day Available"},
    {"caller": "Dinesh", "primary": "TELUGU", "secondary_1": "KANNADA", "tertiary": "HINDI", "quaternary": "ENGLISH", "availability": "Full Day Available"},
    {"caller": "Sneha", "primary": "GUJARATI", "secondary_1": "MARATHI", "tertiary": "HINDI", "quaternary": "NONE", "availability": "Full Day Available"},
    {"caller": "Pooja", "primary": "HINDI", "secondary_1": "ENGLISH", "tertiary": "NONE", "quaternary": "NONE", "availability": "Full Day Available"},
    {"caller": "Likhitha", "primary": "TAMIL", "secondary_1": "MALAYALAM", "tertiary": "HINDI", "quaternary": "ENGLISH", "availability": "Full Day Available"},
    {"caller": "Suchalita", "primary": "BENGALI", "secondary_1": "HINDI", "tertiary": "ENGLISH", "quaternary": "NONE", "availability": "Full Day Available"},
]

DEFAULT_LANGUAGE_ALIASES: Dict[str, str] = {
    "PUNJABI": "HINDI",
    "OTHERS:PUNJABI": "HINDI",
    "OTHERS: PUNJABI": "HINDI",
}

CALL_OUTCOMES: List[str] = [
    "Pending",
    "Connected / Confirmed",
    "Rescheduled",
    "Callback",
    "Cancel Confirmed",
    "Not Reachable",
    "Wrong Number",
    "No Action Needed",
]

DONE_OUTCOMES = {
    "Connected / Confirmed",
    "Rescheduled",
    "Callback",
    "Cancel Confirmed",
    "Not Reachable",
    "Wrong Number",
    "No Action Needed",
}

VALID_CALLED_TO = {"Patient", "Caregiver", "Patient & Caregiver"}

LANGUAGE_OPTIONS = [
    "NONE", "HINDI", "ENGLISH", "MARATHI", "TAMIL", "TELUGU",
    "KANNADA", "MALAYALAM", "BENGALI", "GUJARATI", "PUNJABI", "ODIA", "ASSAMESE", "URDU",
]
AVAILABILITY_STATUSES: List[str] = [
    "Full Day Available", "First Half Leave", "Second Half Leave", "Full Day Leave",
]

AI_SHEET_NAME = "Daily AI Calling List"
IST = timezone(timedelta(hours=5, minutes=30))
PENDING_KEY = "ct_pending_tasks_v2"
DB_PATH = "call_tracker.db"


def today_ist():
    return datetime.now(IST).date()


def norm_text(val: Any) -> str:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    s = str(val).strip()
    if s.lower() in {"nan", "none", "nat", "null"}:
        return ""
    return s


def norm_lang(val: Any) -> str:
    s = norm_text(val).upper()
    if not s or s in {"0", "0.0", "UNKNOWN", "N/A", "NA", "NONE"}:
        return "UNKNOWN"
    if "/" in s:
        parts = [p.strip() for p in s.split("/") if p.strip()]
        if parts:
            s = parts[0]
    return s if s and s not in {"0", "0.0", "UNKNOWN", "N/A", "NA", "NONE"} else "UNKNOWN"


def norm_id(val: Any) -> str:
    return norm_text(val).upper()


def is_caller_active(availability: str) -> bool:
    return availability in {"Full Day Available", "First Half Leave", "Second Half Leave"}


def is_ai_slot_row(row: Any) -> bool:
    action = str(row.get("clean_action", "") if isinstance(row, dict) else getattr(row, "clean_action", "")).upper()
    source = str(row.get("source_tab", "") if isinstance(row, dict) else getattr(row, "source_tab", ""))
    return source == "AI Calling List" or "AI SELECTED" in action


def is_ticket_row(row: Any) -> bool:
    source = str(row.get("source_tab", "") if isinstance(row, dict) else getattr(row, "source_tab", ""))
    return source == "Tickets"


def is_read_only_outcome_row(row: Any) -> bool:
    return is_ai_slot_row(row) or is_ticket_row(row)


def is_row_outcome_complete(row: Any) -> bool:
    if is_read_only_outcome_row(row):
        return True
    get = row.get if isinstance(row, dict) else lambda k, d="": getattr(row, k, d)
    outcome = norm_text(get("call_outcome", "Pending"))
    called_to = norm_text(get("called_to", ""))
    comment = norm_text(get("comment", ""))
    return (outcome in DONE_OUTCOMES) and (called_to in VALID_CALLED_TO) and bool(comment)


def build_5min_slots() -> List[Dict[str, Any]]:
    """10:00 AM to 6:00 PM 5-minute slots with 1:00-2:00 PM Ops Reset & Leave Window."""
    slots: List[Dict[str, Any]] = []
    cur = datetime.combine(today_ist(), time(10, 0))
    end = datetime.combine(today_ist(), time(18, 0))
    while cur < end:
        label = cur.strftime("%H:%M")
        t_val = cur.time()
        if time(13, 0) <= t_val < time(13, 30):
            slots.append({"label": label, "kind": "break", "tag": "Break"})
        elif time(13, 30) <= t_val < time(13, 45):
            slots.append({"label": label, "kind": "leave_window", "tag": "Leave Check"})
        elif time(13, 45) <= t_val < time(14, 0):
            slots.append({"label": label, "kind": "catchup", "tag": "Catch-up"})
        else:
            slots.append({"label": label, "kind": "call", "tag": ""})
        cur += timedelta(minutes=5)
    return slots


SLOTS_5MIN = build_5min_slots()
CALL_SLOT_LABELS = [s["label"] for s in SLOTS_5MIN if s["kind"] == "call"]


def pg_connect():
    cfg = st.secrets["postgres"]
    return psycopg.connect(
        host=cfg["host"],
        port=int(cfg.get("port", 5432)),
        dbname=cfg["dbname"],
        user=cfg["user"],
        password=cfg["password"],
        sslmode="require",
        connect_timeout=12,
        row_factory=dict_row,
    )


def init_db(db_path=None):
    with pg_connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM public.ct_call_logs LIMIT 0")


def load_excel_data(file_bytes: bytes, sheet_name: Optional[str] = None) -> Tuple[pd.DataFrame, pd.DataFrame, List[str]]:
    excel_file = pd.ExcelFile(io.BytesIO(file_bytes), engine="openpyxl")
    sheets = excel_file.sheet_names
    target_sheet = sheet_name if sheet_name in sheets else (
        "Manual Calling List" if "Manual Calling List" in sheets else None
    )
    if target_sheet is None or target_sheet.strip().casefold() == AI_SHEET_NAME.casefold():
        raise ValueError("Manual Calling List sheet required for caller assignments")
    raw_df = pd.read_excel(excel_file, sheet_name=target_sheet)
    for col in EXPECTED_25_COLUMNS:
        if col not in raw_df.columns:
            raw_df[col] = None

    df = raw_df.copy()
    df["row_order"] = range(1, len(df) + 1)
    df["clean_identifier"] = df["identifier"].apply(norm_id)
    df["clean_language"] = df["language_preference"].apply(norm_lang)
    df["clean_action"] = df["final_action"].apply(lambda x: norm_text(x).upper() or "UNSPECIFIED")
    df["action_filter_group"] = df["clean_action"].apply(
        lambda x: "MANUAL CALL" if x in {"KEEP", "MANUAL CALL"} else ("AI SELECTED - NOT IN PANEL" if x.startswith("AI SELECTED - NOT IN PANEL") else x)
    )
    df["clean_reason"] = df["final_action_reason"].apply(lambda x: norm_text(x) or "No reason provided")
    df["clean_status"] = df["engagement_status"].apply(lambda x: norm_text(x) or "UNKNOWN")
    df["clean_name"] = df["patient_name"].apply(lambda x: norm_text(x) or "Unknown Patient")
    df["clean_phone"] = df["all_phone_numbers"].apply(norm_text)

    pref_cols = [c for c in raw_df.columns if str(c).strip().lower() in {"preferred_caller", "preferred caller", "caller_override"}]
    df["clean_preferred_caller"] = raw_df[pref_cols[0]].apply(norm_text) if pref_cols else ""

    def _fmt_dt(val: Any) -> str:
        if val is None or (isinstance(val, float) and pd.isna(val)):
            return ""
        try:
            dt = pd.to_datetime(val)
            if pd.isna(dt):
                return norm_text(val)
            return dt.strftime("%Y-%m-%d") if (dt.hour == 0 and dt.minute == 0 and dt.second == 0) else dt.strftime("%Y-%m-%d %H:%M")
        except Exception:
            return norm_text(val)

    for col in df.columns:
        if pd.api.types.is_datetime64_any_dtype(df[col]):
            df[col] = df[col].apply(_fmt_dt)
        elif df[col].dtype == object:
            df[col] = df[col].apply(lambda v: _fmt_dt(v) if isinstance(v, (datetime, pd.Timestamp)) else (None if (isinstance(v, float) and pd.isna(v)) else v))

    df["clean_scheduled_dt"] = df["scheduled_datetime"].apply(_fmt_dt)
    df["clean_reporting_dt"] = df["reporting_date"].apply(_fmt_dt)
    df["session_slot"] = df.apply(lambda r: " | ".join([p for p in [norm_text(r["ct_session_name"]), r["clean_scheduled_dt"]] if p]), axis=1)

    id_counts = df["clean_identifier"].value_counts()
    dup_ids = set(id_counts[id_counts > 1].index)
    df["is_duplicate_id"] = df["clean_identifier"].isin(dup_ids)
    df["duplicate_count"] = df["clean_identifier"].map(id_counts).fillna(1).astype(int)
    duplicates_df = df[df["is_duplicate_id"]].sort_values(["clean_identifier", "row_order"]).copy()

    df["source_tab"] = "Manual Calling List"
    df["requested_session_date_clean"] = df["clean_scheduled_dt"]
    df["ticket_id_clean"] = ""
    df["requested_by_clean"] = ""
    df["priority_clean"] = ""
    df["ticket_status_clean"] = ""
    df["special_instructions_clean"] = ""
    df["row_uid"] = [f"MAN__{r.clean_identifier or 'NOID'}__R{r.row_order}" for r in df.itertuples()]
    return df, duplicates_df, sheets


def load_tickets_data(file_bytes: bytes, sheet_name: Optional[str] = None) -> pd.DataFrame:
    if file_bytes[:2] != b"PK":
        raw_tdf = pd.read_csv(io.BytesIO(file_bytes), encoding="utf-8-sig", dtype=str)
    else:
        excel_file = pd.ExcelFile(io.BytesIO(file_bytes), engine="openpyxl")
        sheets = excel_file.sheet_names
        ticket_candidates = [name for name in sheets if str(name).strip().lower() in {"tickets", "ticket"}]
        target_sheet = sheet_name if sheet_name in sheets else (ticket_candidates[0] if ticket_candidates else sheets[0])
        raw_tdf = pd.read_excel(excel_file, sheet_name=target_sheet, dtype=str)
    if raw_tdf is None or raw_tdf.empty:
        return pd.DataFrame()

    col_map_lower = {str(c).strip().lower(): c for c in raw_tdf.columns}
    pick = lambda cands: next((col_map_lower[c.lower()] for c in cands if c.lower() in col_map_lower), None)

    c_pid = pick(["patient id", "patient_id", "identifier"])
    c_tid = pick(["ticket id", "ticket_id", "id"])
    c_req_by = pick(["requested by", "requested_by"])
    c_req_dt = pick(["requested sessions date", "requested session date", "requested_sessions_date"])
    c_onb_dt = pick(["patient onboarding/ renewal start date", "onboarding_date"])
    c_lang = pick(["language preference", "language_preference", "language"])
    c_inst = pick(["special instructions", "special_instructions", "instructions"])
    c_prio = pick(["priority"])
    c_status = pick(["status"])
    c_remarks = pick(["remarks", "comment"])

    def _fmt_t_dt(val: Any) -> str:
        if val is None or (isinstance(val, float) and pd.isna(val)):
            return ""
        try:
            dt = pd.to_datetime(val)
            return norm_text(val) if pd.isna(dt) else (dt.strftime("%Y-%m-%d") if (dt.hour == 0 and dt.minute == 0 and dt.second == 0) else dt.strftime("%Y-%m-%d %H:%M"))
        except Exception:
            return norm_text(val)

    cols_list = list(raw_tdf.columns)
    rows: List[Dict[str, Any]] = []
    for idx, r in enumerate(raw_tdf.itertuples(index=False), start=1):
        val = lambda c: r[cols_list.index(c)] if (c and c in cols_list) else None
        pid_clean = norm_id(val(c_pid))
        tid_clean = norm_text(val(c_tid))
        req_by_clean = norm_text(val(c_req_by))
        req_dt_clean = _fmt_t_dt(val(c_req_dt))
        onb_dt_clean = _fmt_t_dt(val(c_onb_dt))
        lang_clean = norm_lang(val(c_lang))
        inst_clean = norm_text(val(c_inst))
        prio_clean = norm_text(val(c_prio)) or "Normal"
        status_clean = norm_text(val(c_status)) or "New"
        remarks_clean = norm_text(val(c_remarks))
        parts = [p for p in [
            f"Req Date: {req_dt_clean}" if req_dt_clean else "",
            f"By: {req_by_clean}" if req_by_clean else "",
            f"Priority: {prio_clean}" if prio_clean.lower() not in {"norrmal", "normal"} else "",
            inst_clean if inst_clean.lower() not in {"", "nil", "nil.", "na", "anytime"} else "",
        ] if p]
        rows.append({
            "row_order": idx, "source_tab": "Tickets", "clean_identifier": pid_clean,
            "clean_name": f"Ticket Patient ({pid_clean})" if pid_clean else "Ticket Patient",
            "ticket_id_clean": tid_clean, "requested_by_clean": req_by_clean,
            "requested_session_date_clean": req_dt_clean, "onboarding_date_clean": onb_dt_clean,
            "clean_language": lang_clean, "special_instructions_clean": inst_clean,
            "priority_clean": prio_clean, "ticket_status_clean": status_clean, "remarks_clean": remarks_clean,
            "clean_action": "TICKET CALL (MANUAL)", "action_filter_group": "TICKET CALL",
            "clean_reason": " | ".join(parts) if parts else "Ticket calling request",
            "clean_reporting_dt": "", "session_slot": f"Req Session: {req_dt_clean}" if req_dt_clean else "Ticket Request",
            "clean_phone": "", "clean_preferred_caller": "", "row_uid": f"TKT__{pid_clean or 'NOID'}__R{idx}",
        })
    return pd.DataFrame(rows)


def load_special_requests(file_bytes: bytes) -> pd.DataFrame:
    book = pd.ExcelFile(io.BytesIO(file_bytes), engine="openpyxl")
    sheet = next((x for x in book.sheet_names if x.strip().casefold() == "special requests"), None)
    if sheet is None:
        return pd.DataFrame(columns=["identifier", "reason", "resolution"])
    df = pd.read_excel(book, sheet_name=sheet)
    if len(df.columns) < 3:
        return pd.DataFrame(columns=["identifier", "reason", "resolution"])
    out = df.iloc[:, :3].copy()
    out.columns = ["identifier", "reason", "resolution"]
    out["identifier"] = out["identifier"].apply(norm_id)
    return out[out["identifier"] != ""]


def load_ai_calling_data(file_bytes: bytes) -> pd.DataFrame:
    excel = pd.ExcelFile(io.BytesIO(file_bytes), engine="openpyxl")
    sheet = next((name for name in excel.sheet_names if name.strip().casefold() == AI_SHEET_NAME.casefold()), None)
    if sheet is None:
        return pd.DataFrame()
    df = pd.read_excel(excel, sheet_name=sheet, dtype={"identifier": str})
    df.columns = [str(c).strip().lower() for c in df.columns]
    missing = {"identifier", "language_preference", "calling_category"}.difference(df.columns)
    if missing:
        raise ValueError("Daily AI Calling List missing columns: " + ", ".join(sorted(missing)))
    df["identifier"] = df["identifier"].apply(norm_id)
    df = df[df["identifier"] != ""].copy()
    df["language_preference"] = df["language_preference"].apply(norm_lang)
    df["calling_category"] = df["calling_category"].fillna("").astype(str)
    return df.drop_duplicates(subset=["identifier"], keep="first").reset_index(drop=True)


def ai_export_data(df: pd.DataFrame, upload_date) -> pd.DataFrame:
    dates = ", ".join((upload_date + timedelta(days=i)).strftime("%d-%b-%Y") for i in (2, 3, 4))
    return pd.DataFrame({"Patient ID": df["identifier"].astype(str).tolist(), "Language Preference": df["language_preference"].tolist(), "Slot Available": [dates] * len(df)})


def ai_excel_bytes(df: pd.DataFrame) -> bytes:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, sheet_name="AI_Calling_Export", index=False)
    return buf.getvalue()


def resolve_target_language(raw_lang: str, aliases: Dict[str, str]) -> str:
    cleaned = {norm_lang(k): norm_lang(v) for k, v in (aliases or {}).items() if norm_lang(k) != "UNKNOWN" and norm_lang(v) != "UNKNOWN"}
    lang = norm_lang(raw_lang)
    if "PUNJABI" in lang:
        lang = "HINDI"
    seen = set()
    while lang in cleaned and lang not in seen:
        seen.add(lang)
        lang = cleaned[lang]
    return lang


def _caller_language_tier(caller_row: Dict[str, Any], target_lang: str) -> Optional[int]:
    if target_lang == "UNKNOWN":
        return None
    for idx, col in enumerate(["primary", "secondary_1", "tertiary", "quaternary"], start=1):
        if norm_lang(caller_row.get(col, "NONE")) == target_lang:
            return idx
    return None


def assign_calls_balanced(df, callers_df, aliases, manual_overrides=None, existing_assignments=None, locked_row_uids=None):
    manual_overrides = manual_overrides or {}
    existing_assignments = existing_assignments or {}
    locked_row_uids = locked_row_uids or set()
    active_callers = [r._asdict() for r in callers_df.itertuples() if is_caller_active(str(r.availability))]
    active_by_caller = {c["caller"]: c for c in active_callers}
    active_by_lower = {str(c["caller"]).strip().lower(): c["caller"] for c in active_callers}
    active_names = [c["caller"] for c in active_callers]
    total_load = {n: 0 for n in active_names}
    primary_load = {n: 0 for n in active_names}

    assigned_caller_list, match_reason_list, resolved_lang_list = [], [], []
    unknown_lang_ids: Dict[str, List[str]] = {}
    for row in df.itertuples():
        uid = row.row_uid
        raw_lang = row.clean_language
        resolved_lang = resolve_target_language(raw_lang, aliases)
        resolved_lang_list.append(resolved_lang)
        prev_caller = existing_assignments.get(uid, "")
        if uid in locked_row_uids and prev_caller in active_names:
            assigned_caller_list.append(prev_caller)
            total_load[prev_caller] += 1
            if _caller_language_tier(active_by_caller[prev_caller], resolved_lang) == 1:
                primary_load[prev_caller] += 1
            match_reason_list.append(f"Sticky -> {prev_caller}")
            continue
        pref_raw = norm_text(getattr(row, "clean_preferred_caller", "") or manual_overrides.get(uid, "") or manual_overrides.get(resolved_lang, ""))
        if pref_raw and active_by_lower.get(pref_raw.lower()):
            matched = active_by_lower[pref_raw.lower()]
            assigned_caller_list.append(matched)
            total_load[matched] += 1
            if _caller_language_tier(active_by_caller[matched], resolved_lang) == 1:
                primary_load[matched] += 1
            match_reason_list.append(f"Preferred -> {matched}")
            continue
        if not active_callers:
            assigned_caller_list.append("Unassigned")
            match_reason_list.append("No active caller")
            continue
        chosen, chosen_tier = None, None
        for tier in (1, 2, 3, 4):
            pool = [c["caller"] for c in active_callers if _caller_language_tier(c, resolved_lang) == tier]
            if pool:
                chosen = min(pool, key=lambda n: (primary_load[n] if tier == 1 else total_load[n], total_load[n], active_names.index(n)))
                chosen_tier = tier
                break
        if chosen is not None:
            assigned_caller_list.append(chosen)
            total_load[chosen] += 1
            if chosen_tier == 1:
                primary_load[chosen] += 1
            match_reason_list.append(f"T{chosen_tier} [{resolved_lang}]")
        else:
            chosen = min(active_names, key=lambda n: (total_load[n], active_names.index(n)))
            assigned_caller_list.append(chosen)
            total_load[chosen] += 1
            match_reason_list.append(f"Fallback [{resolved_lang}]")
            unknown_lang_ids.setdefault(resolved_lang, []).append(row.clean_identifier or uid)

    out = df.copy()
    out["resolved_language"] = resolved_lang_list
    out["assigned_caller"] = assigned_caller_list
    out["assignment_basis"] = match_reason_list
    out["reassigned_from"] = out.get("reassigned_from", pd.Series([""] * len(out), index=out.index))
    return out, unknown_lang_ids


def get_reassignment_pool(df: pd.DataFrame, callers_df: pd.DataFrame):
    status_map = {str(r.caller): str(r.availability) for r in callers_df.itertuples()}
    inactive = {c for c, s in status_map.items() if s in {"Full Day Leave", "Second Half Leave"} or not is_caller_active(s)}
    receivers = [str(r.caller) for r in callers_df.itertuples() if str(r.availability) in {"Full Day Available", "First Half Leave"}] or [str(r.caller) for r in callers_df.itertuples() if is_caller_active(str(r.availability))]
    pool = df[df["assigned_caller"].isin(inactive) & (df["call_outcome"].fillna("Pending") == "Pending")].copy()
    return pool, sorted(inactive), receivers


def apply_uniform_reassignment(df: pd.DataFrame, callers_df: pd.DataFrame):
    pool_df, _, receivers = get_reassignment_pool(df, callers_df)
    if pool_df.empty or not receivers:
        return df.copy(), 0
    updated = df.copy()
    pending_counts = {n: int(((updated["assigned_caller"] == n) & (updated["call_outcome"] == "Pending")).sum()) for n in receivers}
    caller_rows = {str(r.caller): r._asdict() for r in callers_df.itertuples()}
    moved = 0
    for idx in pool_df.index:
        prev_caller = str(updated.at[idx, "assigned_caller"])
        lang = str(updated.at[idx, "resolved_language"])
        chosen = min(receivers, key=lambda n: (pending_counts.get(n, 0), _caller_language_tier(caller_rows.get(n, {}), lang) or 99, receivers.index(n)))
        prev_hist = [p for p in str(updated.at[idx, "reassigned_from"] or "").split(" -> ") if p]
        if not prev_hist or prev_hist[-1] != prev_caller:
            prev_hist.append(prev_caller)
        updated.at[idx, "reassigned_from"] = " -> ".join(prev_hist)
        updated.at[idx, "assigned_caller"] = chosen
        updated.at[idx, "assignment_basis"] = f"Handover (from {prev_caller})"
        pending_counts[chosen] = pending_counts.get(chosen, 0) + 1
        moved += 1
    return updated, moved


def save_call_log(row_uid, identifier, assigned_caller, reassigned_from, call_outcome, comment, next_call_date="", called_to="", db_path=None):
    identifier = norm_id(identifier)
    if not identifier or not norm_text(comment) or call_outcome not in DONE_OUTCOMES or called_to not in VALID_CALLED_TO:
        return
    with pg_connect() as conn:
        conn.execute(
            """INSERT INTO public.ct_call_logs
            (call_date, patient_identifier, assigned_caller, reassigned_from,
             call_outcome, comment, next_call_date, called_to, updated_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,NOW())
            ON CONFLICT (call_date, patient_identifier) DO UPDATE SET
            assigned_caller=EXCLUDED.assigned_caller, reassigned_from=EXCLUDED.reassigned_from,
            call_outcome=EXCLUDED.call_outcome, comment=EXCLUDED.comment,
            next_call_date=EXCLUDED.next_call_date, called_to=EXCLUDED.called_to, updated_at=NOW()""",
            (today_ist(), identifier, assigned_caller, reassigned_from, call_outcome, comment, next_call_date, called_to),
        )


def load_call_logs(db_path=None):
    with pg_connect() as conn:
        rows = conn.execute("SELECT patient_identifier, assigned_caller, reassigned_from, call_outcome, comment, next_call_date, called_to, updated_at FROM public.ct_call_logs WHERE call_date=%s", (today_ist(),)).fetchall()
    return {norm_id(r["patient_identifier"]): {**r, "identifier": norm_id(r["patient_identifier"]), "call_outcome": r["call_outcome"] or "Pending", "comment": r["comment"] or "", "called_to": r["called_to"] or "", "next_call_date": r["next_call_date"] or "", "assigned_caller": r["assigned_caller"] or "", "reassigned_from": r["reassigned_from"] or "", "updated_at": str(r["updated_at"] or "")} for r in rows}


def load_past_done_identifiers() -> Set[str]:
    with pg_connect() as conn:
        rows = conn.execute("SELECT DISTINCT patient_identifier, call_outcome FROM public.ct_call_logs WHERE call_date < %s", (today_ist(),)).fetchall()
    return {norm_id(r["patient_identifier"]) for r in rows if (r["call_outcome"] or "") in DONE_OUTCOMES and norm_id(r["patient_identifier"])}


def save_setting(key, payload, db_path=None):
    with pg_connect() as conn:
        conn.execute("INSERT INTO public.ct_app_settings(key,value_json,updated_at) VALUES (%s,%s,NOW()) ON CONFLICT(key) DO UPDATE SET value_json=EXCLUDED.value_json,updated_at=NOW()", (key, Jsonb(payload)))


def load_setting(key, default, db_path=None):
    with pg_connect() as conn:
        row = conn.execute("SELECT value_json FROM public.ct_app_settings WHERE key=%s", (key,)).fetchone()
    return row["value_json"] if row and row["value_json"] is not None else default


def save_shared_workbook(df, duplicates_df, sheets, file_name, sheet_name, tickets_df=None, file_bytes=None, db_path=None):
    if file_bytes is None:
        raise ValueError("Workbook bytes required for persistent storage")
    with pg_connect() as conn:
        conn.execute("INSERT INTO public.ct_shared_workbook(id,file_name,sheet_name,uploaded_at,file_bytes) VALUES (1,%s,%s,NOW(),%s) ON CONFLICT(id) DO UPDATE SET file_name=EXCLUDED.file_name,sheet_name=EXCLUDED.sheet_name,uploaded_at=NOW(),file_bytes=EXCLUDED.file_bytes", (file_name, sheet_name, file_bytes))


def _task_group(row):
    if str(row.get("source_tab", "")) == "Tickets":
        return "Tickets"
    if "AI SELECTED" in str(row.get("clean_action", "")).upper():
        return "AI Selected"
    return ""


def _task_key(row):
    g, i = _task_group(row), norm_id(row.get("clean_identifier", ""))
    return f"{g}|{i}" if g and i else ""


def _task_version(row):
    return str(row.get("ticket_id_clean") or row.get("requested_session_date_clean") or "") if _task_group(row) == "Tickets" else str(row.get("ai_selected_slot_date") or row.get("ai_selected_date_display") or row.get("clean_scheduled_dt") or "")


def _json_row(row):
    clean = {}
    for k, v in row.items():
        if v is None:
            clean[str(k)] = None
        elif isinstance(v, (datetime, pd.Timestamp)):
            clean[str(k)] = v.isoformat()
        elif hasattr(v, "item"):
            clean[str(k)] = v.item()
        else:
            clean[str(k)] = v
    return json.loads(json.dumps(clean, default=str, allow_nan=False))


def register_pending_upload(manual_df, tickets_df):
    tasks = load_setting(PENDING_KEY, {})
    for frame in [f for f in (manual_df, tickets_df) if f is not None and not f.empty]:
        for row in frame.to_dict("records"):
            key = _task_key(row)
            if not key:
                continue
            ver = _task_version(row)
            old = tasks.get(key)
            done = bool(old.get("done")) if (old and old.get("version") == ver) else False
            tasks[key] = {"version": ver, "done": done, "row": _json_row(row)}
    save_setting(PENDING_KEY, tasks)


def mark_pending_task_done(row):
    key = _task_key(row)
    if key:
        tasks = load_setting(PENDING_KEY, {})
        if key in tasks:
            tasks[key]["done"] = True
            save_setting(PENDING_KEY, tasks)


def merge_pending_tasks(manual_df, tickets_df):
    tasks = load_setting(PENDING_KEY, {})
    frames = [f for f in (manual_df, tickets_df) if f is not None and not f.empty]
    combined = pd.concat(frames, ignore_index=True, sort=False)
    ordinary = combined[combined.apply(lambda r: not bool(_task_key(r)), axis=1)].copy()
    pending = [v["row"] for v in tasks.values() if not v.get("done") and v.get("row")]
    if pending:
        ordinary = pd.concat([ordinary, pd.DataFrame(pending)], ignore_index=True, sort=False)
    return ordinary.fillna("")


def _date_only(value):
    try:
        d = pd.to_datetime(value, errors="coerce")
        return d.date() if pd.notna(d) else None
    except Exception:
        return None


def queue_priority(row):
    today = today_ist()
    action = str(row.get("clean_action", "")).upper()
    source = str(row.get("source_tab", ""))
    panel_date = _date_only(row.get("clean_scheduled_dt"))
    ticket_date = _date_only(row.get("requested_session_date_clean"))
    ai_date = _date_only(row.get("ai_selected_slot_date") or row.get("ai_selected_date_display"))
    if source == "Manual Calling List" and "AI SELECTED" not in action and panel_date == today + timedelta(days=1):
        return 1, "Tomorrow Panel"
    if source == "Tickets" and ticket_date == today:
        return 2, "Ticket Today"
    if source == "Tickets" and ticket_date == today + timedelta(days=1):
        return 3, "Ticket Tomorrow"
    if "AI SELECTED" in action and ai_date == today:
        return 4, "AI Slot Today"
    if "AI SELECTED" in action and ai_date == today + timedelta(days=1):
        return 5, "AI Slot Tomorrow"
    if source == "Manual Calling List" and "AI SELECTED" not in action and panel_date == today + timedelta(days=2):
        return 6, "Panel Day After Tomorrow"
    if source == "Tickets":
        return 7, "Remaining Tickets"
    if "AI SELECTED" in action:
        return 8, "Remaining AI Slots"
    return 9, "Other Manual Calls"


def load_latest_upload_metadata():
    with pg_connect() as conn:
        return conn.execute("SELECT file_name, uploaded_at FROM public.ct_shared_workbook WHERE id=1").fetchone()


def load_shared_workbook(db_path=None):
    with pg_connect() as conn:
        row = conn.execute("SELECT file_name,sheet_name,uploaded_at,file_bytes FROM public.ct_shared_workbook WHERE id=1").fetchone()
    if not row or not row["file_bytes"]:
        return None
    uploaded = row["uploaded_at"]
    if uploaded and uploaded.astimezone(IST).date() != today_ist():
        return None
    raw = bytes(row["file_bytes"])
    df, duplicates, sheets = load_excel_data(raw, sheet_name=row["sheet_name"])
    return {
        "special_df": load_special_requests(raw), "ai_df": load_ai_calling_data(raw),
        "ai_upload_date": uploaded.astimezone(IST).date(), "file_name": row["file_name"],
        "sheet_name": row["sheet_name"], "uploaded_at": str(uploaded),
        "df": df, "duplicates_df": duplicates, "tickets_df": load_tickets_data(raw), "sheets": sheets,
    }


def build_appended_master_df(assigned_df, existing_master_df=None):
    with pg_connect() as conn:
        rows = conn.execute("SELECT call_date AS \"Date\", patient_identifier AS \"Identifier\", assigned_caller AS \"Assigned_Caller\", call_outcome AS \"Call_Outcome\", comment AS \"Comment\", called_to AS \"Called_To\", next_call_date AS \"Next_Call_Date\", reassigned_from AS \"Reassigned_From\", updated_at AS \"Updated_At\" FROM public.ct_call_logs ORDER BY call_date DESC, patient_identifier").fetchall()
    return pd.DataFrame(rows, columns=["Date", "Identifier", "Assigned_Caller", "Call_Outcome", "Comment", "Called_To", "Next_Call_Date", "Reassigned_From", "Updated_At"]).fillna("")


def get_past_history_for_identifier(identifier, master_df=None):
    with pg_connect() as conn:
        rows = conn.execute("SELECT call_date AS \"Date\", assigned_caller AS \"Assigned_Caller\", call_outcome AS \"Call_Outcome\", comment AS \"Comment\", called_to AS \"Called_To\", next_call_date AS \"Next_Call_Date\" FROM public.ct_call_logs WHERE patient_identifier=%s AND call_date < %s ORDER BY call_date DESC", (norm_id(identifier), today_ist())).fetchall()
    df = pd.DataFrame(rows)
    return pd.DataFrame(columns=["Date", "Assigned_Caller", "Call_Outcome", "Comment", "Called_To", "Next_Call_Date"]) if df.empty else df.fillna("")


def build_master_excel_bytes(master_df: pd.DataFrame) -> bytes:
    output = io.BytesIO()
    export_df = master_df.copy()
    for col in export_df.columns:
        if isinstance(export_df[col].dtype, pd.DatetimeTZDtype):
            export_df[col] = export_df[col].dt.tz_convert("Asia/Kolkata").dt.tz_localize(None)
        elif export_df[col].dtype == "object":
            export_df[col] = export_df[col].map(lambda v: v.astimezone(IST).replace(tzinfo=None) if isinstance(v, datetime) and v.tzinfo is not None else v)
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        export_df.to_excel(writer, sheet_name="Master_Data", index=False)
    output.seek(0)
    return output.getvalue()


def apply_cross_fill_for_empty_slots(df: pd.DataFrame, callers_df: pd.DataFrame, past_done_ids: Set[str]) -> pd.DataFrame:
    """Fill remaining 5-min caller slots (max 84/caller) from spillover pending rows without touching Done rows."""
    if df is None or df.empty:
        return df
    out = df.copy()
    max_slots = len(CALL_SLOT_LABELS)
    active_callers = [str(r.caller) for r in callers_df.itertuples() if is_caller_active(str(r.availability))]
    if not active_callers:
        return out

    eligible_mask = ~out["clean_identifier"].apply(norm_id).isin(past_done_ids)
    counts = {c: int(((out["assigned_caller"] == c) & eligible_mask).sum()) for c in active_callers}

    # Find donors who have more rows than max_slots
    donor_indices: List[int] = []
    for c in active_callers:
        if counts[c] > max_slots:
            c_rows = list(out[(out["assigned_caller"] == c) & eligible_mask & (out["call_outcome"] == "Pending")].index)
            extra = counts[c] - max_slots
            donor_indices.extend(c_rows[-extra:])

    donor_ptr = 0
    for c in active_callers:
        while counts[c] < max_slots and donor_ptr < len(donor_indices):
            idx = donor_indices[donor_ptr]
            donor_ptr += 1
            prev_caller = str(out.at[idx, "assigned_caller"])
            if prev_caller == c:
                continue
            out.at[idx, "assigned_caller"] = c
            out.at[idx, "reassigned_from"] = f"{prev_caller} (Cross-Fill)" if not str(out.at[idx, "reassigned_from"] or "").strip() else str(out.at[idx, "reassigned_from"])
            out.at[idx, "assignment_status"] = "CROSS-FILLED"
            counts[c] += 1
            counts[prev_caller] = max(0, counts[prev_caller] - 1)
    return out


st.set_page_config(page_title="Daily CT Call Tracker — Caller Tabs", page_icon="🩺", layout="wide", initial_sidebar_state="expanded")

CUSTOM_CSS = """
<style>
    .stApp { background-color: #F6F9FB; color: #1E293B; }
    .hero-banner { background: linear-gradient(120deg, #0F4C5C 0%, #16697A 60%, #1B9AAA 100%); color: #FFFFFF; padding: 1.05rem 1.4rem; border-radius: 14px; margin-bottom: 0.9rem; }
    .lock-bar { background: #FEF2F2; border: 1.5px solid #EF4444; border-left: 6px solid #DC2626; color: #7F1D1D; padding: 0.7rem 1rem; border-radius: 10px; margin-bottom: 0.75rem; font-weight: 600; }
    .slot-strip { display: flex; flex-wrap: wrap; gap: 4px; margin: 0.5rem 0 0.85rem 0; }
    .slot-chip { font-size: 0.72rem; padding: 3px 6px; border-radius: 6px; border: 1px solid #CBD5E1; font-weight: 600; white-space: nowrap; }
    .slot-done { background: #DCFCE7; color: #166534; border-color: #86EFAC; }
    .slot-cur { background: #DBEAFE; color: #1E40AF; border-color: #60A5FA; outline: 2px solid #2563EB; }
    .slot-lock { background: #FEE2E2; color: #991B1B; border-color: #FCA5A5; }
    .slot-open { background: #FFFFFF; color: #334155; }
    .slot-break { background: #E2E8F0; color: #475569; }
    .slot-leave { background: #FEF3C7; color: #92400E; }
</style>
"""
st.markdown(CUSTOM_CSS, unsafe_allow_html=True)
init_db(DB_PATH)


def _merge_saved_logs(df: pd.DataFrame) -> pd.DataFrame:
    logs = load_call_logs(DB_PATH)
    out = df.copy()
    for col, key in [("call_outcome", "call_outcome"), ("comment", "comment"), ("called_to", "called_to"), ("next_call_date", "next_call_date"), ("saved_caller", "assigned_caller"), ("saved_reassigned_from", "reassigned_from")]:
        default_val = "Pending" if col == "call_outcome" else ""
        out[col] = [((logs.get(norm_id(r.clean_identifier)) or {}).get(key) or default_val) for r in out.itertuples()]
    return out


def _run_assignment(force_fresh: bool = False) -> None:
    base_df = st.session_state.get("raw_loaded_df")
    if base_df is None or base_df.empty:
        return
    callers_df = st.session_state["callers_df"]
    aliases = st.session_state["lang_aliases"]
    overrides = st.session_state["manual_overrides"]
    merged = _merge_saved_logs(base_df)
    saved_reassignments = load_setting("reassignments_" + str(today_ist()), {}, DB_PATH)
    existing_map, locked_uids = {}, set()
    if not force_fresh:
        for r in merged.itertuples():
            has_log = (r.call_outcome != "Pending") or bool(str(r.comment).strip())
            caller_cand = r.saved_caller or (str(st.session_state["assigned_df"].loc[r.Index, "assigned_caller"]) if st.session_state.get("assigned_df") is not None and r.Index in st.session_state["assigned_df"].index else "")
            if caller_cand:
                existing_map[r.row_uid] = caller_cand
            if has_log and caller_cand:
                locked_uids.add(r.row_uid)
    if "clean_preferred_caller" not in merged.columns:
        merged["clean_preferred_caller"] = ""
    for idx in merged.index:
        cid = str(merged.at[idx, "clean_identifier"] or "")
        if cid and cid in overrides:
            merged.at[idx, "clean_preferred_caller"] = overrides[cid]
    tickets_base_df = st.session_state.get("tickets_loaded_df")
    combined_input = _merge_saved_logs(merge_pending_tasks(merged, tickets_base_df))
    assigned_df, unknown_lang_map = assign_calls_balanced(combined_input, callers_df, aliases, overrides, existing_map, locked_uids)
    assigned_df["action_filter_group"] = assigned_df["clean_action"].fillna("UNSPECIFIED").astype(str).apply(lambda x: "MANUAL CALL" if x in {"KEEP", "MANUAL CALL"} else ("AI SELECTED - NOT IN PANEL" if x.startswith("AI SELECTED - NOT IN PANEL") else x))
    for idx in assigned_df.index:
        uid = str(assigned_df.at[idx, "row_uid"])
        saved = saved_reassignments.get(uid)
        if saved and str(assigned_df.at[idx, "call_outcome"] or "") not in DONE_OUTCOMES:
            assigned_df.at[idx, "assigned_caller"] = saved["to"]
            assigned_df.at[idx, "reassigned_from"] = saved["from"]
            assigned_df.at[idx, "assignment_basis"] = "Handover"
        prev_r = str(assigned_df.at[idx, "saved_reassigned_from"] or "").strip()
        if prev_r and not str(assigned_df.at[idx, "reassigned_from"] or "").strip():
            assigned_df.at[idx, "reassigned_from"] = prev_r
    assigned_df["assignment_status"] = assigned_df["reassigned_from"].fillna("").astype(str).apply(lambda x: "REASSIGNED" if x.strip() else "ORIGINAL")
    past_done_ids = load_past_done_identifiers()
    if st.session_state.get("auto_cross_fill", True):
        assigned_df = apply_cross_fill_for_empty_slots(assigned_df, callers_df, past_done_ids)
    st.session_state["assigned_df"] = assigned_df
    st.session_state["unknown_lang_map"] = unknown_lang_map
    st.session_state["past_done_ids"] = past_done_ids


def _init_state() -> None:
    if st.session_state.get("active_day") != str(today_ist()):
        for key in ("raw_loaded_df", "tickets_loaded_df", "assigned_df", "file_sig", "shared_file_name", "shared_uploaded_at", "ai_calling_df", "ai_upload_date", "past_done_ids", "locked_row_uid", "locked_caller"):
            st.session_state.pop(key, None)
        st.session_state["active_day"] = str(today_ist())
    st.session_state.setdefault("callers_df", pd.DataFrame(load_setting("callers_master", DEFAULT_CALLERS, DB_PATH)))
    st.session_state.setdefault("lang_aliases", load_setting("lang_aliases", DEFAULT_LANGUAGE_ALIASES, DB_PATH))
    st.session_state.setdefault("manual_overrides", load_setting("manual_overrides", {}, DB_PATH))
    st.session_state.setdefault("assigned_df", None)
    st.session_state.setdefault("duplicates_df", pd.DataFrame())
    st.session_state.setdefault("available_sheets", [])
    st.session_state.setdefault("file_sig", None)
    st.session_state.setdefault("past_done_ids", set())
    st.session_state.setdefault("locked_row_uid", None)
    st.session_state.setdefault("locked_caller", None)
    st.session_state.setdefault("auto_cross_fill", True)
    if st.session_state.get("raw_loaded_df") is None or "tickets_loaded_df" not in st.session_state:
        shared = load_shared_workbook(DB_PATH)
        if shared is not None and not shared["df"].empty:
            st.session_state.update({
                "raw_loaded_df": shared["df"], "tickets_loaded_df": shared.get("tickets_df", pd.DataFrame()),
                "duplicates_df": shared["duplicates_df"], "available_sheets": shared["sheets"],
                "special_requests_df": shared.get("special_df", pd.DataFrame()), "ai_calling_df": shared.get("ai_df", pd.DataFrame()),
                "ai_upload_date": shared.get("ai_upload_date", today_ist()), "shared_file_name": shared["file_name"],
                "shared_uploaded_at": shared["uploaded_at"],
            })
            _run_assignment(force_fresh=False)
    st.session_state.setdefault("ai_calling_df", pd.DataFrame())
    st.session_state.setdefault("ai_upload_date", today_ist())


def render_caller_tab_body(caller_name: str, availability: str, adf: pd.DataFrame, past_done_ids: Set[str], locked_uid: Optional[str], locked_caller: Optional[str]) -> None:
    if availability == "Full Day Leave":
        st.warning(f"🔒 {caller_name} is on Full Day Leave. Done rows are frozen; pending rows are in Lead Handover.")
        st.markdown(_render_slot_strip([], None, None, is_leave=True), unsafe_allow_html=True)
        return

    q_df = adf[
        (~adf["clean_identifier"].apply(norm_id).isin(past_done_ids))
        & (adf["assigned_caller"] == caller_name)
    ].copy()
    if not q_df.empty:
        p_info = q_df.apply(queue_priority, axis=1)
        q_df["priority"] = p_info.map(lambda x: x[0])
        q_df = q_df.sort_values(["priority", "row_order"], kind="stable")

    rows_list = list(q_df.itertuples())
    done_cnt = sum(1 for r in rows_list if is_row_outcome_complete(r))
    fill_cnt = min(len(rows_list), len(CALL_SLOT_LABELS))

    c1, c2, c3 = st.columns(3)
    c1.metric("Slots Filled", f"{fill_cnt}/{len(CALL_SLOT_LABELS)}")
    c2.metric("Done", done_cnt)
    c3.metric("Status", "RED — LOCKED" if (locked_uid and locked_caller == caller_name) else "BLUE — READY")

    if not rows_list:
        st.info("No pending calls in this tab.")
        return

    # Pick active row (auto-first pending, or locked row)
    active_idx = 0
    if locked_uid and locked_caller == caller_name:
        for i, r in enumerate(rows_list):
            if r.row_uid == locked_uid:
                active_idx = i
                break
    else:
        for i, r in enumerate(rows_list):
            if not is_row_outcome_complete(r):
                active_idx = i
                break

    row_labels = [f"{r.clean_identifier} — {r.clean_name}" for r in rows_list]
    is_locked_here = bool(locked_uid and locked_caller == caller_name)
    chosen_label = st.selectbox("Current Patient", options=row_labels, index=active_idx, disabled=is_locked_here, key=f"sel_{caller_name}")
    cur_idx = active_idx if is_locked_here else row_labels.index(chosen_label)
    rec = rows_list[cur_idx]

    st.markdown(_render_slot_strip(rows_list, cur_idx, rec.row_uid if is_locked_here else None, is_leave=False), unsafe_allow_html=True)

    left, right = st.columns([1.25, 1.0], gap="large")
    with left:
        note = f" | From: {rec.reassigned_from}" if norm_text(getattr(rec, "reassigned_from", "")) else ""
        st.markdown(f"**ID:** `{rec.clean_identifier}` | **Name:** {rec.clean_name} | **Lang:** `{rec.clean_language}`{note}")
        st.markdown(f"**Action:** `{rec.clean_action}` — {rec.clean_reason}")
        st.markdown(f"**Phone:** `{rec.clean_phone}` | **Slot:** `{rec.session_slot}`")
        hist = get_past_history_for_identifier(str(rec.clean_identifier))
        if not hist.empty:
            st.dataframe(hist, width="stretch", hide_index=True, height=130)

    with right:
        if is_read_only_outcome_row(rec):
            st.info("Read-only row (AI / Ticket).")
        else:
            cur_out = str(rec.call_outcome or "Pending")
            new_out = st.selectbox("Outcome", options=CALL_OUTCOMES, index=CALL_OUTCOMES.index(cur_out) if cur_out in CALL_OUTCOMES else 0, key=f"o_{caller_name}_{rec.row_uid}")
            c_pat = st.checkbox("Patient", value=("Patient" in str(rec.called_to or "")), key=f"p_{caller_name}_{rec.row_uid}")
            c_cg = st.checkbox("Caregiver", value=("Caregiver" in str(rec.called_to or "")), key=f"g_{caller_name}_{rec.row_uid}")
            new_cmt = st.text_area("Comment", value=str(rec.comment or ""), height=85, key=f"c_{caller_name}_{rec.row_uid}")
            next_dt = st.text_input("Next Date", value=str(rec.next_call_date or ""), key=f"n_{caller_name}_{rec.row_uid}") if new_out == "Callback" else ""

            if st.button("Save & Next", type="primary", key=f"save_next_{caller_name}_{rec.row_uid}"):
                if new_out not in DONE_OUTCOMES or not (c_pat or c_cg) or not new_cmt.strip() or (new_out == "Callback" and not next_dt.strip()):
                    st.session_state["locked_row_uid"] = rec.row_uid
                    st.session_state["locked_caller"] = caller_name
                    st.error("Outcome, Patient/Caregiver, aur Comment bharo.")
                else:
                    called_to_val = "Patient & Caregiver" if (c_pat and c_cg) else ("Patient" if c_pat else "Caregiver")
                    save_call_log(rec.row_uid, rec.clean_identifier, caller_name, str(rec.reassigned_from or ""), new_out, new_cmt.strip(), next_dt.strip(), called_to_val, DB_PATH)
                    mark_pending_task_done(rec._asdict())
                    st.session_state["locked_row_uid"] = None
                    st.session_state["locked_caller"] = None
                    _run_assignment(force_fresh=False)
                    st.rerun()


def _render_slot_strip(rows_list: List[Any], cur_idx: Optional[int], locked_uid: Optional[str], is_leave: bool) -> str:
    call_ptr = 0
    chips: List[str] = []
    for s in SLOTS_5MIN:
        lbl = s["label"]
        if is_leave:
            chips.append(f"<span class='slot-chip slot-break'>{lbl} Leave</span>")
            continue
        if s["kind"] == "break":
            chips.append(f"<span class='slot-chip slot-break'>{lbl} Break</span>")
            continue
        if s["kind"] == "leave_window":
            chips.append(f"<span class='slot-chip slot-leave'>{lbl} 1:30 Leave</span>")
            continue
        if s["kind"] == "catchup":
            chips.append(f"<span class='slot-chip slot-leave'>{lbl} Catch-up</span>")
            continue
        if call_ptr < len(rows_list):
            r = rows_list[call_ptr]
            if locked_uid and r.row_uid == locked_uid:
                cls = "slot-lock"
            elif call_ptr == cur_idx:
                cls = "slot-cur"
            elif is_row_outcome_complete(r):
                cls = "slot-done"
            else:
                cls = "slot-open"
            chips.append(f"<span class='slot-chip {cls}'>{lbl} {_html.escape(str(r.clean_identifier))}</span>")
            call_ptr += 1
        else:
            chips.append(f"<span class='slot-chip slot-open'>{lbl} Free</span>")
    return "<div class='slot-strip'>" + "".join(chips) + "</div>"


_init_state()

st.markdown("""
<div class="hero-banner">
    <div style="font-size:1.35rem;font-weight:700;">Caller Tabs • 5-Min Slots (10 AM–6 PM) • Strict Outcome Lock</div>
    <div style="font-size:0.85rem;opacity:0.9;">Green = Done • Blue = Current • Red = Lock • 1:00–2:00 PM Ops Reset</div>
</div>
""", unsafe_allow_html=True)

adf = st.session_state.get("assigned_df")
past_done_ids: Set[str] = st.session_state.get("past_done_ids", set())
locked_uid = st.session_state.get("locked_row_uid")
locked_caller = st.session_state.get("locked_caller")

if locked_uid and adf is not None and not adf.empty:
    m = adf[adf["row_uid"] == locked_uid]
    if m.empty or is_row_outcome_complete(m.iloc[0]):
        st.session_state["locked_row_uid"] = None
        st.session_state["locked_caller"] = None
        locked_uid = None
        locked_caller = None

callers_df = st.session_state["callers_df"]
caller_rows = [(str(r.caller), str(r.availability)) for r in callers_df.itertuples()]

with st.sidebar:
    st.markdown("### Ops Control")
    auto_cf = st.toggle("Auto Cross-Fill Empty Slots", value=st.session_state.get("auto_cross_fill", True))
    if auto_cf != st.session_state.get("auto_cross_fill", True):
        st.session_state["auto_cross_fill"] = auto_cf
        _run_assignment(force_fresh=False)
        st.rerun()
    latest_upload = load_latest_upload_metadata()
    if latest_upload:
        st.caption(f"Shared: {latest_upload['file_name']}")

if locked_uid and locked_caller:
    st.markdown(f"<div class='lock-bar'>🔒 {locked_caller} ke tab mein lock active hai ({locked_uid}). Pehle Save & Next karo.</div>", unsafe_allow_html=True)
    render_caller_tab_body(locked_caller, "Full Day Available", adf, past_done_ids, locked_uid, locked_caller)
else:
    tab_names = [f"{c} ({'Leave' if av == 'Full Day Leave' else 'Queue'})" for c, av in caller_rows] + ["Lead War Room", "Upload & Master"]
    tabs = st.tabs(tab_names)
    for i, (c_name, c_av) in enumerate(caller_rows):
        with tabs[i]:
            if adf is None or adf.empty:
                st.info("Upload workbook in Upload & Master tab.")
            else:
                render_caller_tab_body(c_name, c_av, adf, past_done_ids, locked_uid, locked_caller)

    with tabs[len(caller_rows)]:
        st.subheader("Lead War Room (1:30 PM Leave & Handover)")
        if adf is not None and not adf.empty:
            suppressed = int(adf["clean_identifier"].apply(norm_id).isin(past_done_ids).sum())
            k1, k2, k3 = st.columns(3)
            k1.metric("Total Rows", len(adf))
            k2.metric("Suppressed (Past Done)", suppressed)
            k3.metric("Pending", int((adf["call_outcome"] == "Pending").sum()))

            pool_df, affected, receivers = get_reassignment_pool(adf, callers_df)
            st.write(f"Leave Callers: `{affected}` | Receivers: `{receivers}` | Pending Handover: **{len(pool_df)}**")
            if not pool_df.empty and st.button("Approve Handover (Pending Only)", type="primary"):
                reassigned_df, moved = apply_uniform_reassignment(adf, callers_df)
                st.session_state["assigned_df"] = reassigned_df
                saved_moves = load_setting("reassignments_" + str(today_ist()), {}, DB_PATH)
                for r in reassigned_df.itertuples():
                    if str(r.reassigned_from or "").strip() and str(r.assignment_basis).startswith("Handover"):
                        saved_moves[str(r.row_uid)] = {"from": str(r.reassigned_from), "to": str(r.assigned_caller)}
                save_setting("reassignments_" + str(today_ist()), saved_moves, DB_PATH)
                st.success(f"Moved {moved} pending rows.")
                st.rerun()

            summary = adf.groupby("assigned_caller").agg(total=("row_uid", "count"), done=("call_outcome", lambda s: int(s.isin(DONE_OUTCOMES).sum()))).reset_index()
            summary["pending"] = summary["total"] - summary["done"]
            st.dataframe(summary, width="stretch", hide_index=True)

    with tabs[len(caller_rows) + 1]:
        up = st.file_uploader("Upload Workbook (.xlsx)", type=["xlsx"], key="up_xlsx")
        if up is not None:
            fb = up.getvalue()
            sig = (up.name, hashlib.sha256(fb).hexdigest())
            if st.session_state.get("file_sig") != sig:
                df_l, dups_l, sh_l = load_excel_data(fb, sheet_name="Manual Calling List")
                t_l = load_tickets_data(fb)
                st.session_state.update({
                    "raw_loaded_df": df_l, "tickets_loaded_df": t_l, "duplicates_df": dups_l,
                    "available_sheets": sh_l, "ai_calling_df": load_ai_calling_data(fb),
                    "ai_upload_date": today_ist(), "file_sig": sig,
                })
                save_shared_workbook(df_l, dups_l, sh_l, up.name, "Manual Calling List", t_l, fb, DB_PATH)
                register_pending_upload(df_l, t_l)
                _run_assignment(force_fresh=False)
                st.success("Uploaded & assigned.")
                st.rerun()

        ed_c = st.data_editor(callers_df, num_rows="dynamic", width="stretch", key="lead_callers_editor")
        if st.button("Save Availability & Re-Balance", type="primary"):
            st.session_state["callers_df"] = ed_c
            save_setting("callers_master", ed_c.to_dict(orient="records"), DB_PATH)
            _run_assignment(force_fresh=False)
            st.rerun()

        master_df = build_appended_master_df(adf)
        st.download_button("Download Master Data (.xlsx)", build_master_excel_bytes(master_df), file_name="CT_Master_Data.xlsx")
