import math
import uuid
import hashlib
import hmac
from datetime import datetime
import pytz
import pandas as pd
import streamlit as st
import gspread
from google.oauth2.service_account import Credentials
from streamlit_geolocation import streamlit_geolocation

# ---------------------------------------------------------------------------
# 1. PAGE CONFIGURATION & TIMEZONE SETUP
# ---------------------------------------------------------------------------
st.set_page_config(
    page_title="Duty Post QR Verification",
    page_icon="🛡️",
    layout="centered"
)

IST = pytz.timezone("Asia/Kolkata")


def get_ist_now():
    """Returns current timezone-aware datetime in Indian Standard Time."""
    return datetime.now(IST)


# ---------------------------------------------------------------------------
# 2. SHIFT SESSION TOKEN HELPERS (PERSISTENT LOGIN ACROSS NEW QR CAMERA TABS)
# ---------------------------------------------------------------------------
def generate_shift_token(officer_id, date_str):
    """Generates a deterministic daily HMAC token so officers stay logged in across new tabs."""
    secret_key = str(st.secrets.get("admin_pin", "default_patrol_secret")).encode("utf-8")
    msg = f"{officer_id}:{date_str}".encode("utf-8")
    return hmac.new(secret_key, msg, hashlib.sha256).hexdigest()[:16]


def verify_shift_token(officer_id, token, date_str):
    """Validates the daily shift token passed via URL or saved in browser cookies."""
    if not officer_id or not token:
        return False
    expected = generate_shift_token(officer_id, date_str)
    return hmac.compare_digest(expected, str(token))


# ---------------------------------------------------------------------------
# 3. GOOGLE SHEETS CONNECTION & CACHING
# ---------------------------------------------------------------------------
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive"
]


@st.cache_resource
def get_gspread_client():
    """Authenticates with Google Cloud using credentials stored in st.secrets."""
    creds_dict = dict(st.secrets["gcp_service_account"])
    creds = Credentials.from_service_account_info(creds_dict, scopes=SCOPES)
    return gspread.authorize(creds)


def get_spreadsheet():
    """Opens the Patrol_DB spreadsheet configured in st.secrets."""
    client = get_gspread_client()
    sheet_name = st.secrets.get("sheet_name", "Patrol_DB")
    return client.open(sheet_name)


@st.cache_data(ttl=300)
def load_master_data():
    """
    Loads Posts and Officers master tables with a 5-minute cache
    to prevent hitting Google Sheets API read limits during peak shifts.
    """
    sh = get_spreadsheet()
    posts_records = sh.worksheet("Posts").get_all_records()
    officers_records = sh.worksheet("Officers").get_all_records()
    posts_df = pd.DataFrame(posts_records)
    officers_df = pd.DataFrame(officers_records)
    if not posts_df.empty:
        posts_df["Post_ID"] = posts_df["Post_ID"].astype(str).str.strip().str.upper()
    if not officers_df.empty:
        officers_df["Officer_ID"] = officers_df["Officer_ID"].astype(str).str.strip().str.upper()
        officers_df["PIN"] = officers_df["PIN"].astype(str).str.strip()
    return posts_df, officers_df


def load_logs_data():
    """Loads live patrol logs without caching so supervisors see real-time updates."""
    sh = get_spreadsheet()
    logs_records = sh.worksheet("Logs").get_all_records()
    return pd.DataFrame(logs_records)


def append_patrol_log(row_values):
    """Appends a single verified or flagged scan entry to the Logs worksheet."""
    sh = get_spreadsheet()
    sh.worksheet("Logs").append_row(row_values, value_input_option="USER_ENTERED")


# ---------------------------------------------------------------------------
# 4. HAVERSINE GEOFENCING CALCULATION
# ---------------------------------------------------------------------------
def calculate_distance_meters(lat1, lon1, lat2, lon2):
    """
    Calculates straight-line distance (in meters) between two GPS coordinates
    using the Haversine formula.
    """
    earth_radius_m = 6371000.0
    phi1 = math.radians(float(lat1))
    phi2 = math.radians(float(lat2))
    delta_phi = math.radians(float(lat2) - float(lat1))
    delta_lambda = math.radians(float(lon2) - float(lon1))

    a = (
        math.sin(delta_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(delta_lambda / 2.0) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return round(earth_radius_m * c, 1)


# ---------------------------------------------------------------------------
# 5. ROUND-BY-ROUND PAIRING ENGINE (PER POST & PER OFFICER)
# ---------------------------------------------------------------------------
def build_round_summary(posts_df, day_logs):
    """
    Pairs Check-In and Check-Out scans sequentially per Post_ID and Officer_ID
    so multiple rounds by the same or different officers are tracked separately.
    """
    if posts_df.empty:
        return pd.DataFrame()

    summary_rows = []
    for _, p_row in posts_df.iterrows():
        pid = p_row["Post_ID"]
        pname = p_row["Post_Name"]
        p_logs = day_logs[day_logs["Post_ID"] == pid].copy() if not day_logs.empty else pd.DataFrame()

        if p_logs.empty:
            summary_rows.append({
                "Post ID": pid,
                "Post Name": pname,
                "Round": "-",
                "Officer": "-",
                "Check-In": "-",
                "Check-Out": "-",
                "Dwell Time (Mins)": "-",
                "Status": "❌ Pending"
            })
            continue

        p_logs["Parsed_Time"] = pd.to_datetime(p_logs["Timestamp_IST"])
        p_logs = p_logs.sort_values("Parsed_Time")

        # Pair Check-In -> Check-Out sequentially for each officer at this post
        post_rounds = []
        for officer_id, off_group in p_logs.groupby("Officer_ID", sort=False):
            off_name = off_group["Officer_Name"].iloc[0]
            open_checkin = None

            for _, row in off_group.iterrows():
                stype = str(row["Scan_Type"]).strip()
                t_val = row["Parsed_Time"]
                t_str = str(row["Timestamp_IST"]).split(" ")[-1]
                is_alert = str(row["Status"]).strip() != "Verified"

                if stype == "Check-In":
                    # Close any previous unclosed Check-In before opening a new one
                    if open_checkin is not None:
                        post_rounds.append({
                            "Officer": off_name,
                            "In_Time": open_checkin["t_val"],
                            "In_Str": open_checkin["t_str"],
                            "Out_Str": "In Progress",
                            "Dwell": "-",
                            "Alert": open_checkin["alert"]
                        })
                    open_checkin = {"t_val": t_val, "t_str": t_str, "alert": is_alert}

                elif stype == "Check-Out":
                    if open_checkin is not None:
                        dwell_mins = round((t_val - open_checkin["t_val"]).total_seconds() / 60.0, 1)
                        post_rounds.append({
                            "Officer": off_name,
                            "In_Time": open_checkin["t_val"],
                            "In_Str": open_checkin["t_str"],
                            "Out_Str": t_str,
                            "Dwell": max(dwell_mins, 0.0),
                            "Alert": open_checkin["alert"] or is_alert
                        })
                        open_checkin = None
                    else:
                        # Check-Out recorded without a prior Check-In
                        post_rounds.append({
                            "Officer": off_name,
                            "In_Time": t_val,
                            "In_Str": "-",
                            "Out_Str": t_str,
                            "Dwell": "-",
                            "Alert": is_alert
                        })

            if open_checkin is not None:
                post_rounds.append({
                    "Officer": off_name,
                    "In_Time": open_checkin["t_val"],
                    "In_Str": open_checkin["t_str"],
                    "Out_Str": "In Progress",
                    "Dwell": "-",
                    "Alert": open_checkin["alert"]
                })

        # Sort all rounds for this post chronologically and assign Round 1, Round 2...
        post_rounds.sort(key=lambda x: x["In_Time"])
        for idx, rnd in enumerate(post_rounds, start=1):
            if rnd["Alert"]:
                status_badge = "⚠️ Flagged (Range)"
            elif rnd["Out_Str"] == "In Progress":
                status_badge = "🟡 Checked In"
            else:
                status_badge = "✅ Completed"

            summary_rows.append({
                "Post ID": pid,
                "Post Name": pname,
                "Round": f"Round {idx}",
                "Officer": rnd["Officer"],
                "Check-In": rnd["In_Str"],
                "Check-Out": rnd["Out_Str"],
                "Dwell Time (Mins)": rnd["Dwell"],
                "Status": status_badge
            })

    return pd.DataFrame(summary_rows)


# ---------------------------------------------------------------------------
# 6. FIELD OFFICER VIEW (TRIGGERED WHEN ?post=POST_ID IS IN URL)
# ---------------------------------------------------------------------------
def render_field_officer_view(post_id_param):
    st.title("🛡️ Duty Post Check-In / Out")
    posts_df, officers_df = load_master_data()

    if posts_df.empty:
        st.error("Master 'Posts' sheet is empty. Contact Control Room.")
        return

    post_id_clean = str(post_id_param).strip().upper()
    matched_post = posts_df[posts_df["Post_ID"] == post_id_clean]

    if matched_post.empty:
        st.error(f"Invalid QR Code: Post ID '{post_id_clean}' not found in system.")
        return

    post_info = matched_post.iloc[0]
    post_name = post_info["Post_Name"]
    target_lat = float(post_info["Latitude"])
    target_lon = float(post_info["Longitude"])
    allowed_radius = float(post_info.get("Allowed_Radius_m", 40))

    st.info(f"**Checkpoint:** {post_name} (`{post_id_clean}`)")

    # Check if officer already has an active shift session (via st.context.cookies or session_state)
    today_str = get_ist_now().strftime("%Y-%m-%d")
    cookie_oid = st.context.cookies.get("patrol_oid", "").strip().upper()
    cookie_tok = st.context.cookies.get("patrol_tok", "").strip()

    active_oid = st.session_state.get("saved_officer_id", "")
    if not active_oid and verify_shift_token(cookie_oid, cookie_tok, today_str):
        active_oid = cookie_oid
        st.session_state["saved_officer_id"] = active_oid

    # Step A: Capture Officer Live GPS Location
    st.subheader("1. Location Verification")
    st.caption("Tap the location button below and allow GPS access to confirm your physical presence at the post.")
    loc = streamlit_geolocation()

    user_lat = loc.get("latitude") if isinstance(loc, dict) else None
    user_lon = loc.get("longitude") if isinstance(loc, dict) else None

    if user_lat is None or user_lon is None:
        st.warning("Waiting for GPS coordinates... Tap the target icon above to fetch location.")
        return

    distance_m = calculate_distance_meters(user_lat, user_lon, target_lat, target_lon)
    is_within_range = distance_m <= allowed_radius

    if is_within_range:
        st.success(f"Location Verified: **{distance_m} m** from post (Allowed: {allowed_radius} m)")
        scan_status = "Verified"
    else:
        st.error(f"Out of Range Warning: You are **{distance_m} m** away from {post_name} (Limit: {allowed_radius} m).")
        scan_status = "Out of Range"

    # Step B: Officer Credentials & Patrol Log Form
    st.subheader("2. Officer Details & Status")

    # Allow switching officer if needed
    if active_oid:
        matched_active = officers_df[officers_df["Officer_ID"] == active_oid]
        if not matched_active.empty:
            active_name = matched_active.iloc[0]["Officer_Name"]
            col_who, col_switch = st.columns([3, 1])
            with col_who:
                st.success(f"Active Shift Session: **{active_name}** (`{active_oid}`)")
            with col_switch:
                if st.button("Switch User"):
                    st.session_state.pop("saved_officer_id", None)
                    st.rerun()

    with st.form("patrol_scan_form", clear_on_submit=False):
        if active_oid and not officers_df[officers_df["Officer_ID"] == active_oid].empty:
            officer_id_input = active_oid
            pin_verified_by_session = True
        else:
            officer_id_input = st.text_input("Service / Force ID", autocomplete="username").strip().upper()
            pin_input = st.text_input("4-Digit PIN", type="password", autocomplete="current-password").strip()
            pin_verified_by_session = False

        scan_type = st.radio("Scan Action", ["Check-In (Arrival)", "Check-Out (Departure)"], horizontal=True)
        remarks = st.text_input("Remarks / Ground Observation (Optional)", placeholder="All clear / Any issue noted")

        submitted = st.form_submit_button("Submit Post Check", use_container_width=True)

    if submitted:
        if pin_verified_by_session:
            matched_officer = officers_df[officers_df["Officer_ID"] == officer_id_input]
        else:
            if not officer_id_input or not pin_input:
                st.warning("Please enter both Service ID and PIN.")
                return
            matched_officer = officers_df[
                (officers_df["Officer_ID"] == officer_id_input) & (officers_df["PIN"] == pin_input)
            ]

        if matched_officer.empty:
            st.error("Authentication Failed: Invalid Service ID or PIN.")
            return

        # Save active session + set 12-hour browser cookie so new QR tabs skip PIN entry
        st.session_state["saved_officer_id"] = officer_id_input
        shift_token = generate_shift_token(officer_id_input, today_str)
        st.components.v1.html(
            f"""
            <script>
                document.cookie = "patrol_oid={officer_id_input}; max-age=43200; path=/; SameSite=Lax";
                document.cookie = "patrol_tok={shift_token}; max-age=43200; path=/; SameSite=Lax";
            </script>
            """,
            height=0,
        )

        officer_name = matched_officer.iloc[0]["Officer_Name"]
        now_ist = get_ist_now()
        log_id = f"LOG-{now_ist.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:4].upper()}"
        date_str = now_ist.strftime("%Y-%m-%d")
        timestamp_str = now_ist.strftime("%Y-%m-%d %H:%M:%S")
        clean_scan_type = "Check-In" if "Check-In" in scan_type else "Check-Out"

        row_to_insert = [
            log_id,
            date_str,
            timestamp_str,
            officer_id_input,
            officer_name,
            post_id_clean,
            post_name,
            clean_scan_type,
            round(float(user_lat), 6),
            round(float(user_lon), 6),
            distance_m,
            scan_status,
            remarks.strip() if remarks else "All Clear"
        ]

        with st.spinner("Recording log to server..."):
            append_patrol_log(row_to_insert)

        st.success(f"Logged **{clean_scan_type}** at **{post_name}** for **{officer_name}** at `{timestamp_str} IST`.")


# ---------------------------------------------------------------------------
# 7. SUPERVISOR DASHBOARD VIEW (DEFAULT WHEN NO ?post= PARAMETER IS PASSED)
# ---------------------------------------------------------------------------
def render_supervisor_dashboard():
    st.title("📊 Supervisory Patrol Dashboard")

    if not st.session_state.get("admin_authenticated", False):
        st.subheader("Control Room / Supervisor Login")
        with st.form("admin_login_form"):
            admin_pin = st.text_input("Enter Supervisor Admin PIN", type="password")
            login_btn = st.form_submit_button("Access Dashboard")

        if login_btn:
            expected_pin = str(st.secrets.get("admin_pin", ""))
            if admin_pin and admin_pin == expected_pin:
                st.session_state["admin_authenticated"] = True
                st.rerun()
            else:
                st.error("Incorrect Admin PIN.")
        return

    # Top controls
    col_date, col_officer, col_refresh, col_logout = st.columns([2, 2, 1, 1])
    with col_date:
        selected_date = st.date_input("Patrol Date", value=get_ist_now().date())
    with col_refresh:
        st.write("")
        st.write("")
        if st.button("🔄 Refresh"):
            st.cache_data.clear()
            st.rerun()
    with col_logout:
        st.write("")
        st.write("")
        if st.button("🔒 Logout"):
            st.session_state["admin_authenticated"] = False
            st.rerun()

    posts_df, officers_df = load_master_data()
    logs_df = load_logs_data()

    date_str = selected_date.strftime("%Y-%m-%d")
    if logs_df.empty:
        day_logs = pd.DataFrame()
    else:
        logs_df["Date"] = logs_df["Date"].astype(str).str.strip()
        day_logs = logs_df[logs_df["Date"] == date_str].copy()

    # Officer Filter Dropdown
    officer_options = ["All Officers"]
    if not day_logs.empty:
        officer_options += sorted(day_logs["Officer_Name"].dropna().unique().tolist())
    with col_officer:
        selected_officer = st.selectbox("Filter by Officer", officer_options)

    if selected_officer != "All Officers" and not day_logs.empty:
        day_logs = day_logs[day_logs["Officer_Name"] == selected_officer].copy()

    # Build Round-by-Round Summary
    round_summary_df = build_round_summary(posts_df, day_logs)

    # Metric Summary Cards
    total_posts = len(posts_df)
    covered_posts = day_logs["Post_ID"].nunique() if not day_logs.empty else 0
    total_rounds = len(round_summary_df[round_summary_df["Round"] != "-"]) if not round_summary_df.empty else 0
    flagged_scans = len(day_logs[day_logs["Status"] != "Verified"]) if not day_logs.empty else 0

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Total Posts", total_posts)
    m2.metric("Posts Covered", f"{covered_posts} / {total_posts}")
    m3.metric("Rounds Completed", total_rounds)
    m4.metric("Range Alerts", flagged_scans)

    st.divider()

    # Section A: Round-by-Round Coverage & Dwell Time Analysis
    st.subheader(f"1. Round-by-Round Post Coverage & Dwell Time ({date_str})")
    if not round_summary_df.empty:
        st.dataframe(round_summary_df, use_container_width=True, hide_index=True)

    # Section B: Detailed Chronological Scan Log & Transit Time
    st.subheader("2. Detailed Patrol Timeline & Transit Intervals")
    if day_logs.empty:
        st.info("No patrol scans recorded for this selection yet.")
    else:
        day_logs["Parsed_Time"] = pd.to_datetime(day_logs["Timestamp_IST"])
        day_logs = day_logs.sort_values(["Officer_ID", "Parsed_Time"])
        day_logs["Mins_Since_Prev_Scan"] = (
            day_logs.groupby("Officer_ID")["Parsed_Time"].diff().dt.total_seconds().div(60).round(1)
        )
        display_cols = [
            "Timestamp_IST", "Officer_Name", "Post_Name", "Scan_Type",
            "Distance_m", "Status", "Mins_Since_Prev_Scan", "Remarks"
        ]
        st.dataframe(day_logs[display_cols], use_container_width=True, hide_index=True)


# ---------------------------------------------------------------------------
# 8. MAIN APPLICATION ROUTER
# ---------------------------------------------------------------------------
def main():
    post_param = st.query_params.get("post")
    if post_param:
        render_field_officer_view(post_param)
    else:
        render_supervisor_dashboard()


if __name__ == "__main__":
    main()
