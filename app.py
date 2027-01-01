from __future__ import annotations

import hmac
import json
import os
import tempfile
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any

import streamlit as st
from dotenv import load_dotenv

load_dotenv()


def _hydrate_env_from_streamlit_secrets() -> None:
    """Copy Streamlit Community Cloud secrets into os.environ (never overwrites local .env)."""
    try:
        items = list(st.secrets.items())
    except Exception:
        return
    for key, val in items:
        if key in os.environ and os.environ[key].strip():
            continue
        if isinstance(val, (dict, list)):
            os.environ[key] = json.dumps(val)
        else:
            os.environ[key] = str(val)


_hydrate_env_from_streamlit_secrets()

from captions import generate_captions  # noqa: E402
from drive import IMAGE_EXTS, VIDEO_EXTS  # noqa: E402
from prices_store import (  # noqa: E402
    DEFAULT_STATUSES,
    DEFAULT_UNITS,
    format_price_list_for_caption,
    format_price_list_for_led_text,
    items_from_editor_rows,
    load_prices,
    parse_whatsapp_price_list,
    save_prices,
)
from queue_store import (  # noqa: E402
    build_whatsapp_message,
    create_job,
    execute_job,
    format_ist,
    list_jobs,
    now_ist,
    update_job,
)
from retry_utils import env_bool  # noqa: E402

LOGO_PATH = Path(__file__).parent / "assets" / "beerich_logo.jpg"

st.set_page_config(
    page_title="Bee Rich Fish Corner — Post Studio",
    page_icon=str(LOGO_PATH) if LOGO_PATH.is_file() else "🐟",
    layout="centered",
)

st.markdown(
    """
    <style>
      .block-container { padding-top: 2.6rem; padding-bottom: 3rem; max-width: 720px; }
      [data-testid="stImage"] img { object-fit: contain; height: auto !important; }
      div.stButton > button[kind="primary"] {
          width: 100%; padding: 0.7rem 1rem; font-weight: 600; border-radius: 10px;
          background: #1B7FA8; border-color: #1B7FA8; color: #ffffff;
      }
      div.stButton > button[kind="primary"]:hover {
          background: #156688; border-color: #156688;
      }
      div.stButton > button { border-radius: 10px; }
      .br-badge {
          display: inline-block; padding: 3px 10px; border-radius: 999px;
          font-size: 0.78rem; font-weight: 600; margin-right: 6px;
      }
      .br-dry { background: #fef3c7; color: #92400e; }
      .br-live { background: #dcfce7; color: #166534; }
    </style>
    """,
    unsafe_allow_html=True,
)


def _render_brand_header(subtitle: str, badge_html: str = "") -> None:
    if LOGO_PATH.is_file():
        c_logo, c_title = st.columns([1, 4], vertical_alignment="center")
        with c_logo:
            st.image(str(LOGO_PATH), width=120)
        with c_title:
            st.markdown(
                f"<h2 style='margin:0;color:#D14727'>Bee Rich Fish Corner</h2>"
                f"<div style='margin-top:4px'>{badge_html}"
                f"<span style='color:#1B7FA8;font-size:0.9rem;font-weight:500'>{subtitle}</span></div>",
                unsafe_allow_html=True,
            )
    else:
        st.markdown(
            f"<h2 style='margin-bottom:0.1rem;color:#D14727'>Bee Rich Fish Corner</h2>"
            f"{badge_html}<span style='color:#1B7FA8;font-size:0.9rem'>{subtitle}</span>",
            unsafe_allow_html=True,
        )


def _check_password() -> bool:
    expected = os.getenv("APP_PASSWORD", "").strip()
    if not expected:
        return True
    if st.session_state.get("auth_ok"):
        return True

    _render_brand_header("Private Daily Posting Studio")
    entered = st.text_input("Password", type="password", placeholder="Enter password")
    if st.button("Sign In", type="primary"):
        if hmac.compare_digest(entered, expected):
            st.session_state["auth_ok"] = True
            st.rerun()
        else:
            st.error("Wrong password. Please try again.")
    return False


def _detect_media_type(filename: str) -> str:
    ext = Path(filename).suffix.lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in IMAGE_EXTS:
        return "image"
    raise ValueError(f"Unsupported file format: {ext}")


def _render_result_badges(results: dict[str, dict[str, str]]) -> None:
    if not results:
        return
    order = ("instagram", "facebook", "youtube")
    labels = {"instagram": "Instagram", "facebook": "Facebook", "youtube": "YouTube Shorts"}
    for plat in order:
        if plat not in results:
            continue
        res = results[plat]
        status = res.get("status", "")
        url = res.get("post_url", "")
        err = res.get("error", "")
        if status in {"success", "dry_run"}:
            suffix = " (DRY RUN)" if status == "dry_run" else ""
            if url:
                st.success(f"**{labels[plat]}{suffix}:** [{url}]({url})")
            else:
                st.success(f"**{labels[plat]}{suffix}:** Posted")
        elif status.startswith("skipped"):
            st.info(f"**{labels[plat]}:** {status}")
        else:
            st.error(f"**{labels[plat]} failed:** {err or status}")


def _render_new_post_tab(dry_run: bool) -> None:
    st.subheader("1. Upload today's video or photo")
    uploaded = st.file_uploader(
        "Drop a Tamil-voice fish-cutting video (.mp4 / .mov) or photo (.jpg / .png)",
        type=["mp4", "mov", "m4v", "webm", "jpg", "jpeg", "png", "webp"],
    )
    optional_note = st.text_area(
        "Optional note (offer, festival wish, or extra fish names)",
        placeholder="Leave blank if spoken clearly in Tamil inside the video!",
        height=70,
    )
    use_price_list = st.checkbox(
        "Include today's saved Price Board items in Gemini captions",
        value=True,
    )

    if uploaded is not None:
        media_type = _detect_media_type(uploaded.name)
        file_bytes = uploaded.getvalue()
        if media_type == "video":
            st.video(file_bytes)
        else:
            st.image(file_bytes, use_container_width=True)

        if st.button("✨ Generate Tamil + English Captions", type="primary"):
            with st.spinner("Gemini is listening to the video and writing captions..."):
                try:
                    combined_note = optional_note.strip()
                    if use_price_list:
                        try:
                            price_note = format_price_list_for_caption(load_prices())
                            if price_note:
                                combined_note = (
                                    f"{combined_note}\n\n{price_note}".strip()
                                    if combined_note
                                    else price_note
                                )
                        except Exception:
                            pass
                    with tempfile.TemporaryDirectory(prefix="beerich_ui_") as tmp:
                        tmp_path = Path(tmp) / uploaded.name
                        tmp_path.write_bytes(file_bytes)
                        captions, warnings = generate_captions(
                            tmp_path,
                            target_date=now_ist().strftime("%Y-%m-%d"),
                            media_type=media_type,
                            note_text=combined_note,
                        )
                    st.session_state["captions"] = captions
                    st.session_state["caption_warnings"] = warnings
                    st.session_state["caption_file_name"] = uploaded.name
                    st.session_state.pop("last_job", None)
                    st.success("Captions ready! Review or edit below.")
                except Exception as exc:
                    st.error(f"Could not generate captions: {exc}")

    captions: dict[str, Any] = st.session_state.get("captions") or {}
    if captions:
        for warn in st.session_state.get("caption_warnings", []):
            st.warning(warn)

        st.subheader("2. Review & edit captions")
        ig_caption = st.text_area(
            "Instagram caption (posts 1st)",
            value=captions.get("instagram", ""),
            height=130,
            key="edit_ig",
        )
        fb_caption = st.text_area(
            "Facebook caption",
            value=captions.get("facebook", ""),
            height=120,
            key="edit_fb",
        )
        yt_obj = captions.get("youtube") or {}
        yt_title = st.text_input(
            "YouTube Shorts title (max 70 chars)",
            value=yt_obj.get("title", ""),
            key="edit_yt_title",
        )
        yt_desc = st.text_area(
            "YouTube description",
            value=yt_obj.get("description", ""),
            height=110,
            key="edit_yt_desc",
        )
        yt_tags_raw = st.text_input(
            "YouTube tags (comma-separated)",
            value=", ".join(yt_obj.get("tags", [])),
            key="edit_yt_tags",
        )
        wa_caption = st.text_area(
            "WhatsApp description (links are added automatically below)",
            value=captions.get("whatsapp", ""),
            height=90,
            key="edit_wa",
        )

        st.subheader("3. Choose platforms, privacy & timing")
        c1, c2, c3 = st.columns(3)
        post_ig = c1.checkbox("Instagram (1st)", value=True)
        post_fb = c2.checkbox("Facebook", value=True)
        is_video = uploaded is not None and _detect_media_type(uploaded.name) == "video"
        post_yt = c3.checkbox("YouTube Shorts", value=is_video, disabled=not is_video)

        if not is_video and uploaded is not None:
            st.caption("YouTube Shorts accepts videos only.")

        p1, p2 = st.columns(2)
        yt_privacy = p1.selectbox(
            "YouTube visibility",
            options=["private", "unlisted", "public"],
            index=0,
            format_func=lambda v: v.capitalize(),
        )
        wa_link_choice = p2.radio(
            "Links to include in WhatsApp",
            options=["all", "instagram", "facebook", "youtube_only"],
            index=0,
            format_func=lambda v: {
                "all": "YT + IG + FB",
                "instagram": "YT + IG",
                "facebook": "YT + FB",
                "youtube_only": "YouTube only",
            }[v],
            horizontal=True,
        )

        if post_yt and yt_privacy == "public":
            st.caption(
                "Note: Until Google approves your YouTube API Services audit, YouTube locks API uploads to Private."
            )

        timing = st.radio(
            "When to publish?",
            options=["now", "schedule"],
            format_func=lambda v: "Post Now (Instagram → Facebook → YouTube)" if v == "now" else "Schedule time(s) (IST)",
            horizontal=True,
        )

        per_platform_times: dict[str, str] = {}
        sched_dt_str = format_ist(now_ist())
        if timing == "schedule":
            default_date = (now_ist() + timedelta(days=1)).date() if now_ist().hour >= 14 else now_ist().date()
            sched_mode = st.radio(
                "Schedule mode",
                options=["separate", "same"],
                index=0,
                format_func=lambda v: "Different time per platform (like YT 9:30 / FB 9:50 / IG 11:00)" if v == "separate" else "Same time for all platforms",
                horizontal=True,
            )
            sched_date = st.date_input("Date (IST)", value=default_date)
            if sched_mode == "same":
                default_dt = now_ist() + timedelta(minutes=30)
                sched_time = st.time_input(
                    "Time (IST)",
                    value=dtime(default_dt.hour, (default_dt.minute // 15) * 15),
                    step=900,
                )
                sched_dt_str = f"{sched_date.strftime('%Y-%m-%d')} {sched_time.strftime('%H:%M')}"
            else:
                tc1, tc2, tc3 = st.columns(3)
                yt_t = tc1.time_input("YouTube time", value=dtime(9, 30), step=300, disabled=not (post_yt and is_video))
                fb_t = tc2.time_input("Facebook time", value=dtime(9, 50), step=300, disabled=not post_fb)
                ig_t = tc3.time_input("Instagram time", value=dtime(11, 0), step=300, disabled=not post_ig)
                per_platform_times = {
                    "youtube": f"{sched_date.strftime('%Y-%m-%d')} {yt_t.strftime('%H:%M')}",
                    "facebook": f"{sched_date.strftime('%Y-%m-%d')} {fb_t.strftime('%H:%M')}",
                    "instagram": f"{sched_date.strftime('%Y-%m-%d')} {ig_t.strftime('%H:%M')}",
                }
            st.caption(
                "Scheduled jobs are checked automatically every 15 minutes during morning hours (7:30 AM – 2:15 PM IST)."
            )

        selected_platforms = [
            plat
            for plat, enabled in [
                ("instagram", post_ig),
                ("facebook", post_fb),
                ("youtube", post_yt and is_video),
            ]
            if enabled
        ]

        btn_label = (
            ("🧪 Test Post Now (DRY RUN)" if dry_run else "🚀 Post Now")
            if timing == "now"
            else ("🗓️ Schedule Per-Platform Posts" if per_platform_times else f"🗓️ Schedule for {sched_dt_str} IST")
        )
        if st.button(btn_label, type="primary"):
            if uploaded is None:
                st.error("Please upload a video or photo first.")
            elif not selected_platforms:
                st.error("Select at least one platform.")
            else:
                edited_captions = {
                    "instagram": ig_caption.strip(),
                    "facebook": fb_caption.strip(),
                    "youtube": {
                        "title": yt_title.strip()[:70],
                        "description": yt_desc.strip(),
                        "tags": [t.strip() for t in yt_tags_raw.split(",") if t.strip()],
                    },
                    "whatsapp": wa_caption.strip(),
                }
                media_type = _detect_media_type(uploaded.name)
                try:
                    with tempfile.TemporaryDirectory(prefix="beerich_pub_") as tmp:
                        local_path = Path(tmp) / uploaded.name
                        local_path.write_bytes(uploaded.getvalue())

                        if timing == "now":
                            with st.spinner("Publishing in order: Instagram → Facebook → YouTube..."):
                                job = create_job(
                                    local_media_path=local_path,
                                    file_name=uploaded.name,
                                    media_type=media_type,
                                    platforms=selected_platforms,
                                    youtube_privacy=yt_privacy,
                                    wa_link_choice=wa_link_choice,
                                    captions=edited_captions,
                                    scheduled_for_ist=format_ist(now_ist()),
                                    status="processing",
                                    upload_to_drive=False,
                                )
                                job = execute_job(job, local_path, dry_run=dry_run)
                                update_job(job)
                            st.session_state["last_job"] = job
                        else:
                            if per_platform_times:
                                with st.spinner("Uploading video to Drive and scheduling each platform..."):
                                    created_msgs = []
                                    for plat in selected_platforms:
                                        j_time = per_platform_times[plat]
                                        j = create_job(
                                            local_media_path=local_path,
                                            file_name=uploaded.name,
                                            media_type=media_type,
                                            platforms=[plat],
                                            youtube_privacy=yt_privacy,
                                            wa_link_choice=wa_link_choice,
                                            captions=edited_captions,
                                            scheduled_for_ist=j_time,
                                            status="pending",
                                            upload_to_drive=True,
                                        )
                                        created_msgs.append(f"**{plat.title()}** → `{j_time} IST` (id `{j.job_id}`)")
                                st.success("Scheduled!\n\n" + "\n".join(f"- {m}" for m in created_msgs))
                            else:
                                with st.spinner("Uploading video to Drive and saving schedule..."):
                                    job = create_job(
                                        local_media_path=local_path,
                                        file_name=uploaded.name,
                                        media_type=media_type,
                                        platforms=selected_platforms,
                                        youtube_privacy=yt_privacy,
                                        wa_link_choice=wa_link_choice,
                                        captions=edited_captions,
                                        scheduled_for_ist=sched_dt_str,
                                        status="pending",
                                        upload_to_drive=True,
                                    )
                                st.success(
                                    f"Scheduled! Job `{job.job_id}` will post on **{sched_dt_str} IST** "
                                    f"({', '.join(p.title() for p in job.platforms)}). "
                                    "Check the **History & WhatsApp** tab afterward to copy the WhatsApp message with live links!"
                                )
                except Exception as exc:
                    st.error(f"Action failed: {exc}")

    last_job = st.session_state.get("last_job")
    if last_job is not None:
        st.divider()
        st.subheader("Live Links & Ready-to-Copy WhatsApp")
        _render_result_badges(last_job.results)

        wa_opts = ["all", "instagram", "facebook", "youtube_only"]
        default_wa_idx = wa_opts.index(last_job.wa_link_choice) if last_job.wa_link_choice in wa_opts else 0
        live_choice = st.radio(
            "Switch links inside WhatsApp message:",
            options=wa_opts,
            index=default_wa_idx,
            format_func=lambda v: {
                "all": "YT + IG + FB",
                "instagram": "YT + IG",
                "facebook": "YT + FB",
                "youtube_only": "YouTube only",
            }[v],
            horizontal=True,
            key=f"wa_switch_{last_job.job_id}",
        )
        wa_text = build_whatsapp_message(
            last_job.captions.get("whatsapp", ""),
            last_job.results,
            live_choice,
        )
        st.caption("Tap the copy icon at the top-right corner of the box below to copy for WhatsApp:")
        st.code(wa_text, language=None)


def _render_history_tab() -> None:
    st.subheader("Scheduled & Recent Posts")
    if st.button("🔄 Refresh"):
        st.rerun()

    try:
        jobs = list_jobs(limit=25)
    except Exception as exc:
        st.error(f"Could not read queue from Google Sheet: {exc}")
        return

    if not jobs:
        st.info("No posts yet. Create one in the **New Post** tab!")
        return

    for job in jobs:
        badge = {
            "pending": "🕒 Scheduled",
            "processing": "⏳ Posting...",
            "completed": "✅ Completed",
            "dry_run": "🧪 Dry Run",
            "partial": "⚠️ Partial",
            "failed": "❌ Failed",
            "cancelled": "🚫 Cancelled",
        }.get(job.status, job.status)
        title = f"{badge} | {job.scheduled_for_ist} IST | {job.file_name}"
        with st.expander(title, expanded=(job.status in {"pending", "completed", "dry_run"})):
            st.caption(
                f"Job ID: `{job.job_id}` · Platforms: {', '.join(job.platforms)} · "
                f"YouTube: `{job.youtube_privacy}`"
            )
            _render_result_badges(job.results)

            if job.whatsapp_message:
                hist_opts = ["all", "instagram", "facebook", "youtube_only"]
                hist_idx = hist_opts.index(job.wa_link_choice) if job.wa_link_choice in hist_opts else 0
                choice = st.radio(
                    "WhatsApp links:",
                    options=hist_opts,
                    index=hist_idx,
                    format_func=lambda v: {
                        "all": "YT + IG + FB",
                        "instagram": "YT + IG",
                        "facebook": "YT + FB",
                        "youtube_only": "YouTube only",
                    }[v],
                    horizontal=True,
                    key=f"hist_wa_{job.job_id}",
                )
                msg = build_whatsapp_message(
                    job.captions.get("whatsapp", ""),
                    job.results,
                    choice,
                )
                st.code(msg, language=None)

            if job.status == "pending":
                if st.button("Cancel scheduled post", key=f"cancel_{job.job_id}"):
                    job.status = "cancelled"
                    try:
                        update_job(job)
                        st.success("Cancelled.")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Could not cancel: {exc}")


def _render_led_board_html(items, updated_at: str) -> str:
    rows_html = []
    for item in items:
        if not item.fish_en:
            continue
        if item.status != "Sold Out" and not item.price:
            continue
        badge = (
            "<span style='background:#D14727;color:#fff;padding:2px 8px;border-radius:6px;font-size:0.75rem;margin-left:8px'>SPECIAL</span>"
            if item.special and item.status != "Sold Out"
            else ""
        )
        if item.status == "Sold Out":
            price_html = "<span style='color:#94a3b8;font-size:1.05rem;font-weight:700'>SOLD OUT</span>"
            row_opacity = "0.55"
        else:
            price_html = (
                f"<span style='color:#ffd166;font-size:1.35rem;font-weight:800'>₹{item.price}</span>"
                f"<span style='color:#bae6fd;font-size:0.9rem'>{item.unit}</span>"
            )
            row_opacity = "1"
        tamil_html = (
            f"<div style='color:#bae6fd;font-size:0.92rem'>{item.fish_ta}</div>"
            if item.fish_ta and item.fish_ta != item.fish_en
            else ""
        )
        size_html = (
            f"<div style='color:#e2e8f0;font-size:0.78rem'>({item.size_note})</div>"
            if item.size_note
            else ""
        )
        rows_html.append(
            f"<div style='display:flex;justify-content:space-between;align-items:center;"
            f"padding:9px 14px;border-bottom:1px solid rgba(255,255,255,0.14);opacity:{row_opacity}'>"
            f"<div><div style='font-weight:700;font-size:1.03rem;color:#fff'>{item.fish_en}{badge}</div>"
            f"{tamil_html}{size_html}</div>"
            f"<div style='text-align:right'>{price_html}</div></div>"
        )
    if not rows_html:
        rows_html.append(
            "<div style='padding:24px;text-align:center;color:#bae6fd'>Enter or paste today's prices above and click Save to preview the LED screen board.</div>"
        )
    stamp = f"Updated: {updated_at} IST" if updated_at else "Today's Fresh Catch"
    return (
        "<div style='background:linear-gradient(160deg,#0b2e42 0%,#1B7FA8 100%);"
        "border-radius:16px;padding:18px;border:2px solid #D14727;color:#fff'>"
        "<div style='display:flex;justify-content:space-between;align-items:center;"
        "border-bottom:2px solid #D14727;padding-bottom:10px;margin-bottom:6px'>"
        "<div><div style='font-weight:900;font-size:1.2rem;letter-spacing:0.4px'>BEE RICH FISH CORNER</div>"
        "<div style='font-size:0.75rem;color:#e0f2fe'>Near Derik, Opp. Eden Hall &bull; Nagercoil</div></div>"
        f"<div style='font-size:0.76rem;color:#fde68a;text-align:right'>{stamp}</div></div>"
        + "".join(rows_html)
        + "<div style='margin-top:12px;text-align:center;font-size:0.8rem;color:#e0f2fe'>"
        "Upto 3Kms Surroundings Free Door Delivery &nbsp;|&nbsp; "
        "<b>Order: 7558 104 104</b> &nbsp;|&nbsp; <b>GPay: 81245 20614</b><br/>"
        "<span style='color:#fde68a'>beerich.in</span></div></div>"
    )


def _render_price_board_tab() -> None:
    st.subheader("Daily Price Board (LED Screen & Captions)")
    st.caption(
        "Update today's prices at 8:00 AM — or paste your morning WhatsApp price list below to fill all 20+ items in 1 click!"
    )

    with st.expander("📋 Paste morning WhatsApp price list (auto-fill table)", expanded=False):
        raw_paste = st.text_area(
            "Paste the full Bee Rich WhatsApp price list here",
            height=180,
            placeholder="*1️⃣தூண்டில் நெய்மீன் துண்டு-1KG-1880₹*\n(size 17kg)\n...",
        )
        if st.button("⚡ Parse & Save to Price Board"):
            parsed = parse_whatsapp_price_list(raw_paste)
            if not parsed:
                st.warning("Could not find any price lines like `Item-1KG-580₹`. Check the pasted text.")
            else:
                try:
                    stamp = save_prices(parsed)
                    st.success(f"Imported & saved {len(parsed)} fish items at {stamp} IST!")
                    st.rerun()
                except Exception as exc:
                    st.error(f"Could not save imported prices: {exc}")

    try:
        items = load_prices()
    except Exception as exc:
        st.error(f"Could not load Google Sheet `prices` tab: {exc}")
        return

    updated_at = next((i.updated_at_ist for i in items if i.updated_at_ist), "")
    editor_data = [
        {
            "Fish / Variety": i.fish_en,
            "Tamil Name": i.fish_ta,
            "Price (₹)": i.price,
            "Unit": i.unit if i.unit in DEFAULT_UNITS else "/kg",
            "Size / Note": i.size_note,
            "Status": i.status if i.status in DEFAULT_STATUSES else "Available",
            "Special": i.special,
        }
        for i in items
    ]

    edited_rows = st.data_editor(
        editor_data,
        num_rows="dynamic",
        use_container_width=True,
        column_config={
            "Fish / Variety": st.column_config.TextColumn("Fish / Variety", required=True),
            "Tamil Name": st.column_config.TextColumn("Tamil Name"),
            "Price (₹)": st.column_config.TextColumn("Price (₹)"),
            "Unit": st.column_config.SelectboxColumn("Unit", options=list(DEFAULT_UNITS), default="/kg"),
            "Size / Note": st.column_config.TextColumn("Size / Note"),
            "Status": st.column_config.SelectboxColumn("Status", options=list(DEFAULT_STATUSES), default="Available"),
            "Special": st.column_config.CheckboxColumn("Special", default=False),
        },
        key="price_board_editor",
    )

    if st.button("💾 Save Today's Prices", type="primary"):
        try:
            new_items = items_from_editor_rows(edited_rows)
            stamp = save_prices(new_items)
            st.success(f"Saved {len(new_items)} items to Google Sheet `prices` tab at {stamp} IST!")
            st.rerun()
        except Exception as exc:
            st.error(f"Could not save prices: {exc}")

    st.divider()
    st.subheader("LED Screen Preview")
    st.caption(
        "Ready for a Smart TV / Android TV webpage once purchased — or copy the formatted WhatsApp / LED price list below."
    )
    st.markdown(_render_led_board_html(items, updated_at), unsafe_allow_html=True)

    st.markdown("**Formatted WhatsApp / LED price list (1-tap copy):**")
    st.code(format_price_list_for_led_text(items, updated_at), language=None)


def main() -> None:
    if not _check_password():
        return

    dry_run = env_bool("DRY_RUN", default=True)
    mode_badge = (
        '<span class="br-badge br-dry">DRY RUN MODE (no live posts)</span>'
        if dry_run
        else '<span class="br-badge br-live">LIVE MODE</span>'
    )
    _render_brand_header("Daily Video & Caption Studio", badge_html=mode_badge)

    tab_new, tab_prices, tab_hist = st.tabs(
        ["📤 New Post", "💰 Price Board", "📋 History & WhatsApp"]
    )
    with tab_new:
        _render_new_post_tab(dry_run)
    with tab_prices:
        _render_price_board_tab()
    with tab_hist:
        _render_history_tab()


if __name__ == "__main__":
    main()
