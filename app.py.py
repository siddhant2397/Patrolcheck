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
# Use wide layout so 90+ posts and multi-column tables fit cleanly without wrapping
st.set_page_config(
    page_title="Duty Post QR Verification",
    page_icon="🛡️",
    layout="wide"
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
    """Validates the daily shift token saved in browser cookies."""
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


@st.cache_data(ttl=600)
def load_master_data():
    """
    Loads Posts and Officers master tables with a 10-minute cache
    to prevent hitting Google Sheets API read limits during peak shifts.
    Safely defaults Zone to 'General' if column is not yet added.
    """
    sh = get_spreadsheet()
    posts_records = sh.worksheet("Posts").get_all_records()
    officers_records = sh.worksheet("Officers").get_all_records()
    posts_df = pd.DataFrame(posts_records)
    officers_df = pd.DataFrame(officers_records)

    if not posts_df.empty:
        posts_df["Post_ID"] = posts_df["Post_ID"].astype(str).str.strip().str.upper()
        if "Zone" not in posts_df.columns:
            posts_df["Zone"] = "General"
        else:
            posts_df["Zone"] = posts_df["Zone"].astype(str).str.strip().replace("", "General")

    if not officers_df.empty:
        officers_df["Officer_ID"] = officers_df["Officer_ID"].astype(str).str.strip().str.upper()
        officers_df["PIN"] = officers_df["PIN"].astype(str).str.strip()

    return posts_df, officers_df


@st.cache_data(ttl=30)
def load_logs_data():
    """Loads patrol logs with a 30-second cache (cleared immediately on Refresh click)."""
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
# 5. ROUND-BY-ROUND PAIRING & MASTER MATRIX ENGINE (90+ POSTS READY)
# ---------------------------------------------------------------------------
def analyze_patrol_data(posts_df, day_logs):
    """
    Produces two structured views from raw logs:
    1) rounds_df: Every individual Check-In/Check-Out pair per Post and Officer.
    2) matrix_df: One crisp summary row per Duty Post (ideal for 90+ posts).
    """
    if posts_df.empty:
        return pd.DataFrame(), pd.DataFrame()

    round_rows = []
    matrix_rows = []

    for _, p_row in posts_df.iterrows():
        pid = p_row["Post_ID"]
        pname = p_row["Post_Name"]
        zone = p_row.get("Zone", "General")
        p_logs = day_logs[day_logs["Post_ID"] == pid].copy() if not day_logs.empty else pd.DataFrame()

        if p_logs.empty:
            matrix_rows.append({
                "Post ID": pid,
                "Zone": zone,
                "Post Name": pname,
                "Status": "❌ Pending",
                "Rounds": 0,
                "Last Officer": "-",
                "Last Check-Out": "-",
                "Avg Dwell (Mins)": None
            })
            continue

        p_logs["Parsed_Time"] = pd.to_datetime(p_logs["Timestamp_IST"])
        p_logs = p_logs.sort_values("Parsed_Time")

        # Pair Check-In -> Check-Out sequentially per officer at this post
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
                    if open_checkin is not None:
                        post_rounds.append({
                            "Officer": off_name,
                            "In_Time": open_checkin["t_val"],
                            "In_Str": open_checkin["t_str"],
                            "Out_Str": "In Progress",
                            "Dwell": None,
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
                        post_rounds.append({
                            "Officer": off_name,
                            "In_Time": t_val,
                            "In_Str": "-",
                            "Out_Str": t_str,
                            "Dwell": None,
                            "Alert": is_alert
                        })

            if open_checkin is not None:
                post_rounds.append({
                    "Officer": off_name,
                    "In_Time": open_checkin["t_val"],
                    "In_Str": open_checkin["t_str"],
                    "Out_Str": "In Progress",
                    "Dwell": None,
                    "Alert": open_checkin["alert"]
                })

        post_rounds.sort(key=lambda x: x["In_Time"])

        for idx, rnd in enumerate(post_rounds, start=1):
            if rnd["Alert"]:
                r_status = "⚠️ Range Alert"
            elif rnd["Out_Str"] == "In Progress":
                r_status = "🟡 Checked In"
            else:
                r_status = "✅ Completed"

            round_rows.append({
                "Post ID": pid,
                "Zone": zone,
                "Post Name": pname,
                "Round": f"Round {idx}",
                "Officer": rnd["Officer"],
                "Check-In": rnd["In_Str"],
                "Check-Out": rnd["Out_Str"],
                "Dwell Time (Mins)": rnd["Dwell"],
                "Status": r_status
            })

        # Build 1-row Master Matrix entry for this post
        any_alert = any(r["Alert"] for r in post_rounds)
        any_in_progress = any(r["Out_Str"] == "In Progress" for r in post_rounds)
        valid_dwells = [r["Dwell"] for r in post_rounds if r["Dwell"] is not None]
        avg_dwell = round(sum(valid_dwells) / len(valid_dwells), 1) if valid_dwells else None
        last_rnd = post_rounds[-1]

        if any_alert:
            m_status = "⚠️ Range Alert"
        elif any_in_progress:
            m_status = "🟡 In Progress"
        else:
            m_status = "✅ Covered"

        matrix_rows.append({
            "Post ID": pid,
            "Zone": zone,
            "Post Name": pname,
            "Status": m_status,
            "Rounds": len(post_rounds),
            "Last Officer": last_rnd["Officer"],
            "Last Check-Out": last_rnd["Out_Str"] if last_rnd["Out_Str"] != "In Progress" else f"In @ {last_rnd['In_Str']}",
            "Avg Dwell (Mins)": avg_dwell
        })

    return pd.DataFrame(round_rows), pd.DataFrame(matrix_rows)


# ---------------------------------------------------------------------------
# 6. FIELD OFFICER VIEW (MOBILE OPTIMIZED WHEN ?post=POST_ID IS IN URL)
# ---------------------------------------------------------------------------
def render_field_officer_view(post_id_param):
    # Constrain width on mobile/desktop for a clean single-column phone card
    _, center_col, _ = st.columns([1, 2, 1])
    with center_col:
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
        zone_name = post_info.get("Zone", "General")
        target_lat = float(post_info["Latitude"])
        target_lon = float(post_info["Longitude"])
        allowed_radius = float(post_info.get("Allowed_Radius_m", 40))

        st.info(f"**Checkpoint:** {post_name} (`{post_id_clean}`)  | **Zone:** {zone_name}")

        # Persistent 12-hour session check via cookies
        today_str = get_ist_now().strftime("%Y-%m-%d")
        cookie_oid = st.context.cookies.get("patrol_oid", "").strip().upper()
        cookie_tok = st.context.cookies.get("patrol_tok", "").strip()

        active_oid = st.session_state.get("saved_officer_id", "")
        if not active_oid and verify_shift_token(cookie_oid, cookie_tok, today_str):
            active_oid = cookie_oid
            st.session_state["saved_officer_id"] = active_oid

        # Step A: Live GPS Verification
        st.subheader("1. Location Verification")
        st.caption("Tap the target icon below and allow GPS access to confirm your physical presence.")
        loc = streamlit_geolocation()

        user_lat = loc.get("latitude") if isinstance(loc, dict) else None
        user_lon = loc.get("longitude") if isinstance(loc, dict) else None

        if user_lat is None or user_lon is None:
            st.warning("Waiting for GPS coordinates... Tap the location button above.")
            return

        distance_m = calculate_distance_meters(user_lat, user_lon, target_lat, target_lon)
        is_within_range = distance_m <= allowed_radius

        if is_within_range:
            st.success(f"Location Verified: **{distance_m} m** from post (Limit: {allowed_radius} m)")
            scan_status = "Verified"
        else:
            st.error(f"Out of Range Warning: **{distance_m} m** away from {post_name} (Limit: {allowed_radius} m).")
            scan_status = "Out of Range"

        # Step B: Officer Credentials & Patrol Log Form
        st.subheader("2. Officer Details & Action")

        if active_oid:
            matched_active = officers_df[officers_df["Officer_ID"] == active_oid]
            if not matched_active.empty:
                active_name = matched_active.iloc[0]["Officer_Name"]
                c1, c2 = st.columns([3, 1])
                with c1:
                    st.success(f"Shift Session: **{active_name}** (`{active_oid}`)")
                with c2:
                    if st.button("Switch"):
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
            remarks = st.text_input("Remarks / Observation (Optional)", placeholder="All clear / Any issue noted")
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
# 7. SUPERVISOR COMMAND DASHBOARD (3-TAB HIGH-DENSITY VIEW FOR 90+ POSTS)
# ---------------------------------------------------------------------------
def render_supervisor_dashboard():
    st.title("📊 Supervisory Patrol Command Dashboard")

    if not st.session_state.get("admin_authenticated", False):
        _, login_col, _ = st.columns([1, 1.5, 1])
        with login_col:
            st.subheader("Control Room / Supervisor Login")
            with st.form("admin_login_form"):
                admin_pin = st.text_input("Enter Supervisor Admin PIN", type="password")
                login_btn = st.form_submit_button("Access Dashboard", use_container_width=True)

            if login_btn:
                expected_pin = str(st.secrets.get("admin_pin", ""))
                if admin_pin and admin_pin == expected_pin:
                    st.session_state["admin_authenticated"] = True
                    st.rerun()
                else:
                    st.error("Incorrect Admin PIN.")
        return

    posts_df, _ = load_master_data()
    logs_df = load_logs_data()

    # Global Filter Bar (Date | Zone | Officer | Refresh | Logout)
    f1, f2, f3, f4, f5 = st.columns([1.4, 1.5, 1.5, 0.8, 0.8])
    with f1:
        selected_date = st.date_input("Patrol Date", value=get_ist_now().date())

    date_str = selected_date.strftime("%Y-%m-%d")
    if logs_df.empty:
        day_logs = pd.DataFrame()
    else:
        logs_df["Date"] = logs_df["Date"].astype(str).str.strip()
        day_logs = logs_df[logs_df["Date"] == date_str].copy()

    # Merge Zone onto day_logs from posts_df
    if not day_logs.empty and not posts_df.empty:
        day_logs["Post_ID"] = day_logs["Post_ID"].astype(str).str.strip().str.upper()
        zone_map = posts_df.set_index("Post_ID")["Zone"].to_dict()
        day_logs["Zone"] = day_logs["Post_ID"].map(zone_map).fillna("General")

    zone_options = ["All Zones"] + (sorted(posts_df["Zone"].dropna().unique().tolist()) if not posts_df.empty else [])
    with f2:
        selected_zone = st.selectbox("Filter by Zone", zone_options)

    officer_options = ["All Officers"] + (
        sorted(day_logs["Officer_Name"].dropna().unique().tolist()) if not day_logs.empty else []
    )
    with f3:
        selected_officer = st.selectbox("Filter by Officer", officer_options)

    with f4:
        st.write("")
        st.write("")
        if st.button("🔄 Refresh", use_container_width=True):
            st.cache_data.clear()
            st.rerun()
    with f5:
        st.write("")
        st.write("")
        if st.button("🔒 Logout", use_container_width=True):
            st.session_state["admin_authenticated"] = False
            st.rerun()

    # Apply Zone & Officer Filters
    filtered_posts = posts_df.copy()
    if selected_zone != "All Zones" and not filtered_posts.empty:
        filtered_posts = filtered_posts[filtered_posts["Zone"] == selected_zone].copy()
        if not day_logs.empty:
            day_logs = day_logs[day_logs["Zone"] == selected_zone].copy()

    if selected_officer != "All Officers" and not day_logs.empty:
        day_logs = day_logs[day_logs["Officer_Name"] == selected_officer].copy()

    # Run Analysis Engine
    rounds_df, matrix_df = analyze_patrol_data(filtered_posts, day_logs)

    # Top KPI Strip
    total_posts = len(filtered_posts)
    covered_posts = len(matrix_df[matrix_df["Rounds"] > 0]) if not matrix_df.empty else 0
    pending_posts = max(total_posts - covered_posts, 0)
    total_rounds = int(matrix_df["Rounds"].sum()) if not matrix_df.empty else 0
    range_alerts = len(day_logs[day_logs["Status"] != "Verified"]) if not day_logs.empty else 0

    k1, k2, k3, k4, k5 = st.columns(5)
    k1.metric("Total Posts", total_posts)
    k2.metric("Posts Covered", f"{covered_posts} / {total_posts}")
    k3.metric("Posts Pending", pending_posts)
    k4.metric("Total Rounds", total_rounds)
    k5.metric("Range Alerts", range_alerts)

    # Zone-Wise Progress Overview (Collapsible if many zones)
    if selected_zone == "All Zones" and len(zone_options) > 2 and not matrix_df.empty:
        with st.expander("📍 Zone-by-Zone Coverage Breakdown", expanded=True):
            zone_summary = (
                matrix_df.groupby("Zone", as_index=False)
                .agg(
                    Total_Posts=("Post ID", "count"),
                    Covered=("Rounds", lambda s: int((s > 0).sum())),
                    Total_Rounds=("Rounds", "sum"),
                )
            )
            zone_summary["Pending"] = zone_summary["Total_Posts"] - zone_summary["Covered"]
            zone_summary["Coverage %"] = (
                (zone_summary["Covered"] / zone_summary["Total_Posts"]) * 100
            ).round(1)

            st.dataframe(
                zone_summary,
                use_container_width=True,
                hide_index=True,
                column_config={
                    "Coverage %": st.column_config.ProgressColumn(
                        "Coverage %", format="%.1f%%", min_value=0, max_value=100
                    )
                },
            )

    st.divider()

    # 3 Crisp Tabs for High-Volume Data
    tab_alerts, tab_matrix, tab_timeline = st.tabs([
        f"🚨 Attention Needed ({pending_posts + range_alerts})",
        f"📋 All Duty Posts ({total_posts})",
        f"⏱️ Round-by-Round & Officer Timeline ({total_rounds})"
    ])

    # TAB 1: EXCEPTIONS ONLY (Pending Posts, Range Alerts, Open Check-Ins)
    with tab_alerts:
        c_left, c_right = st.columns(2)
        with c_left:
            st.subheader(f"Unchecked / Pending Posts ({pending_posts})")
            if not matrix_df.empty:
                pending_df = matrix_df[matrix_df["Status"] == "❌ Pending"][["Post ID", "Zone", "Post Name"]]
                if pending_df.empty:
                    st.success("All duty posts in this view have been covered!")
                else:
                    st.dataframe(pending_df, use_container_width=True, hide_index=True, height=380)

        with c_right:
            st.subheader(f"Out-of-Range & Incomplete Scans")
            alert_rows = day_logs[day_logs["Status"] != "Verified"] if not day_logs.empty else pd.DataFrame()
            if alert_rows.empty:
                st.success("Zero out-of-range scan alerts recorded.")
            else:
                st.dataframe(
                    alert_rows[["Timestamp_IST", "Officer_Name", "Post_Name", "Distance_m", "Status", "Remarks"]],
                    use_container_width=True,
                    hide_index=True,
                    height=180
                )

            if not rounds_df.empty:
                open_rounds = rounds_df[rounds_df["Status"] == "🟡 Checked In"]
                if not open_rounds.empty:
                    st.warning(f"Active / Unclosed Check-Ins ({len(open_rounds)})")
                    st.dataframe(
                        open_rounds[["Post ID", "Post Name", "Officer", "Check-In"]],
                        use_container_width=True,
                        hide_index=True,
                        height=160
                    )

    # TAB 2: MASTER 90-POST MATRIX WITH SEARCH & CSV EXPORT
    with tab_matrix:
        s_col1, s_col2, s_col3 = st.columns([2, 1.5, 1])
        with s_col1:
            search_query = st.text_input("🔍 Search Post ID or Post Name", placeholder="e.g., Main Gate or POST_12").strip().lower()
        with s_col2:
            status_filter = st.selectbox("Status Filter", ["All", "✅ Covered", "❌ Pending", "🟡 In Progress", "⚠️ Range Alert"])
        with s_col3:
            st.write("")
            st.write("")
            if not matrix_df.empty:
                csv_bytes = matrix_df.to_csv(index=False).encode("utf-8")
                st.download_button(
                    "⬇️ Export CSV",
                    data=csv_bytes,
                    file_name=f"Patrol_Summary_{date_str}.csv",
                    mime="text/csv",
                    use_container_width=True
                )

        display_matrix = matrix_df.copy()
        if not display_matrix.empty:
            if search_query:
                display_matrix = display_matrix[
                    display_matrix["Post ID"].str.lower().str.contains(search_query)
                    | display_matrix["Post Name"].str.lower().str.contains(search_query)
                ]
            if status_filter != "All":
                display_matrix = display_matrix[display_matrix["Status"] == status_filter]

            st.dataframe(
                display_matrix,
                use_container_width=True,
                hide_index=True,
                height=520,
                column_config={
                    "Avg Dwell (Mins)": st.column_config.NumberColumn("Avg Dwell (Mins)", format="%.1f min")
                },
            )

    # TAB 3: ROUND-BY-ROUND LOGS & OFFICER TRANSIT TIMELINE
    with tab_timeline:
        st.subheader("Individual Round Inspection Durations")
        if rounds_df.empty:
            st.info("No rounds logged yet for this selection.")
        else:
            st.dataframe(
                rounds_df,
                use_container_width=True,
                hide_index=True,
                height=320,
                column_config={
                    "Dwell Time (Mins)": st.column_config.NumberColumn("Dwell Time (Mins)", format="%.1f min")
                },
            )

        st.subheader("Chronological Scan Sequence & Transit Time Between Posts")
        if day_logs.empty:
            st.info("No chronological scan logs available.")
        else:
            day_logs["Parsed_Time"] = pd.to_datetime(day_logs["Timestamp_IST"])
            day_logs = day_logs.sort_values(["Officer_ID", "Parsed_Time"])
            day_logs["Transit_Since_Prev_Min"] = (
                day_logs.groupby("Officer_ID")["Parsed_Time"].diff().dt.total_seconds().div(60).round(1)
            )
            t_cols = [
                "Timestamp_IST", "Officer_Name", "Zone", "Post_Name", "Scan_Type",
                "Distance_m", "Status", "Transit_Since_Prev_Min", "Remarks"
            ]
            st.dataframe(day_logs[t_cols], use_container_width=True, hide_index=True, height=320)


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
